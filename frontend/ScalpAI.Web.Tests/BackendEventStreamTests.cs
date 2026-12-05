using System.Collections.Concurrent;
using Microsoft.Extensions.Options;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;
using ScalpAI.Web.Realtime;
using ScalpAI.Web.Services;

namespace ScalpAI.Web.Tests;

public sealed class BackendEventStreamTests
{
    // 23 + 32 = 55 URL-safe characters: a valid, obviously fake token.
    private const string Token = "test-only-stream-token-0123456789-0123456789-0123456789";
    private const string Changed = """{"version":1,"type":"signals.changed"}""";
    private const string Heartbeat = """{"version":1,"type":"heartbeat"}""";

    [Theory]
    [InlineData(Changed, BackendEventKind.SignalsChanged)]
    [InlineData(Heartbeat, BackendEventKind.Heartbeat)]
    [InlineData("""{"type":"heartbeat","version":1}""", BackendEventKind.Heartbeat)]
    public void ParsesKnownMessages(string text, BackendEventKind expected)
    {
        Assert.True(BackendEventMessage.TryParse(text, out var kind));
        Assert.Equal(expected, kind);
    }

    [Theory]
    [InlineData((string?)null)]
    [InlineData("")]
    [InlineData("not json")]
    [InlineData("[]")]
    [InlineData("\"signals.changed\"")]
    [InlineData("""{"version":1}""")]
    [InlineData("""{"version":2,"type":"signals.changed"}""")]
    [InlineData("""{"version":"1","type":"signals.changed"}""")]
    [InlineData("""{"version":1.5,"type":"signals.changed"}""")]
    [InlineData("""{"version":1,"type":"signals.updated"}""")]
    [InlineData("""{"version":1,"type":null}""")]
    [InlineData("""{"version":1,"type":"signals.changed","items":[]}""")]
    [InlineData("""{"version":1,"type":"signals.changed","version":1}""")]
    public void RejectsAnythingElse(string? text)
    {
        Assert.False(BackendEventMessage.TryParse(text, out _));
    }

    [Theory]
    [InlineData("http://backend:8000/", "ws://backend:8000/api/v1/events")]
    [InlineData("http://backend:8000", "ws://backend:8000/api/v1/events")]
    [InlineData("https://api.example.test/", "wss://api.example.test/api/v1/events")]
    [InlineData("https://api.example.test/scalpai/", "wss://api.example.test/scalpai/api/v1/events")]
    [InlineData("https://api.example.test/scalpai", "wss://api.example.test/scalpai/api/v1/events")]
    [InlineData("https://user:pw@api.example.test:8443/base/?q=1#f", "wss://api.example.test:8443/base/api/v1/events")]
    public void DerivesTheStreamEndpointFromTheBackendBaseUrl(string baseUrl, string expected)
    {
        Assert.Equal(expected, BackendEventsEndpoint.FromBackendBaseUrl(new Uri(baseUrl)).AbsoluteUri);
    }

    [Theory]
    [InlineData("ftp://backend/")]
    [InlineData("ws://backend/")]
    public void RejectsNonHttpBaseUrls(string baseUrl)
    {
        Assert.Throws<ArgumentException>(() => BackendEventsEndpoint.FromBackendBaseUrl(new Uri(baseUrl)));
    }

    [Theory]
    [InlineData(1, 30, 1)]
    [InlineData(2, 30, 2)]
    [InlineData(3, 30, 4)]
    [InlineData(5, 30, 16)]
    [InlineData(6, 30, 30)]
    [InlineData(1000, 30, 30)]
    [InlineData(3, 3, 3)]
    public void ReconnectBackoffIsBounded(int failures, int max, int expectedSeconds)
    {
        Assert.Equal(TimeSpan.FromSeconds(expectedSeconds), BackendEventStreamService.ReconnectDelay(failures, max));
    }

    [Theory]
    [InlineData(false, null, true)]
    [InlineData(true, Token, true)]
    [InlineData(true, null, false)]
    [InlineData(true, "", false)]
    [InlineData(true, "too-short", false)]
    [InlineData(true, "test-only-stream-token-0123456789-0123456789-01234567?=", false)]
    [InlineData(true, Token + "\n", false)]
    public void EnabledStreamRequiresAGeneratedToken(bool enabled, string? token, bool valid)
    {
        Assert.Equal(valid, BackendEventsOptions.HasValidToken(new BackendEventsOptions { Enabled = enabled, Token = token }));
    }

    [Fact]
    public void StatusIsKnownBeforeTheFirstEvent()
    {
        var enabled = new BackendEventStreamStatus(Options.Create(new BackendEventsOptions { Enabled = true, Token = Token }));
        var disabled = new BackendEventStreamStatus(Options.Create(new BackendEventsOptions()));

        Assert.Equal(BackendEventStreamState.Connecting, enabled.State);
        Assert.Equal(BackendEventStreamState.Disabled, disabled.State);
        Assert.True(enabled.Set(BackendEventStreamState.Connected));
        Assert.False(enabled.Set(BackendEventStreamState.Connected));
        Assert.Equal(BackendEventStreamState.Connected, enabled.State);
    }

    [Fact]
    public async Task DisabledStreamNeverConnects()
    {
        var factory = new FakeConnectionFactory();
        var harness = new Harness(factory, enabled: false);

        await harness.Service.StartAsync(CancellationToken.None);
        await harness.Service.ExecuteTask!.WaitAsync(TimeSpan.FromSeconds(10));

        Assert.Empty(factory.Endpoints);
        Assert.Empty(harness.Publisher.Updates);
        Assert.Equal(BackendEventStreamState.Disabled, harness.Status.State);
    }

    [Fact]
    public async Task RepublishesInvalidationsAsFixedUpdatesAndReconnectsWithoutDuplicates()
    {
        var factory = new FakeConnectionFactory();
        factory.Enqueue(new FakeConnection(factory.Idle, Changed, Heartbeat, Heartbeat, Changed, null));
        factory.Enqueue(new FakeConnection(factory.Idle, Changed, Heartbeat));
        var harness = new Harness(factory);

        await harness.RunUntilIdleAsync();

        Assert.Equal(
            new[]
            {
                SignalStreamUpdates.StreamConnected,
                SignalStreamUpdates.SignalsChanged,
                SignalStreamUpdates.SignalsChanged,
                SignalStreamUpdates.StreamDisconnected,
                SignalStreamUpdates.StreamConnected,
                SignalStreamUpdates.SignalsChanged,
            },
            harness.Publisher.Updates.Select(update => update.Type));
        Assert.All(harness.Publisher.Updates, update =>
        {
            Assert.Equal(SignalStreamUpdates.Source, update.Source);
            Assert.Contains(update.Message, new[]
            {
                SignalStreamUpdates.SignalsChangedMessage,
                SignalStreamUpdates.StreamConnectedMessage,
                SignalStreamUpdates.StreamDisconnectedMessage,
            });
        });
        Assert.Equal(new[] { TimeSpan.FromSeconds(1) }, harness.Service.Delays);
        Assert.All(factory.Endpoints, endpoint =>
            Assert.Equal("ws://backend:8000/prefix/api/v1/events", endpoint.AbsoluteUri));
        Assert.All(factory.Tokens, token => Assert.Equal(Token, token));
        Assert.Equal(1024, Assert.Single(factory.MaxMessageBytes.Distinct()));
        Assert.Equal(2, factory.DisposedConnections);
        Assert.DoesNotContain(harness.Logger.Entries, entry => entry.Message.Contains(Token, StringComparison.Ordinal));
    }

    [Fact]
    public async Task InvalidMessagesAndFailuresReconnectWithGrowingBackoff()
    {
        var factory = new FakeConnectionFactory();
        factory.Enqueue(new FakeConnection(factory.Idle, """{"version":1,"type":"signals.changed","detail":"x"}"""));
        factory.EnqueueFailure(new HttpRequestException("connection refused at internal-host:8000"));
        factory.Enqueue(new FakeConnection(factory.Idle, new BackendEventProtocolException()));
        factory.Enqueue(new FakeConnection(factory.Idle, Changed));
        var harness = new Harness(factory);

        await harness.RunUntilIdleAsync();

        Assert.Equal(
            new[]
            {
                SignalStreamUpdates.StreamDisconnected,
                SignalStreamUpdates.StreamConnected,
                SignalStreamUpdates.SignalsChanged,
            },
            harness.Publisher.Updates.Select(update => update.Type));
        Assert.Equal(
            new[] { TimeSpan.FromSeconds(1), TimeSpan.FromSeconds(2), TimeSpan.FromSeconds(4) },
            harness.Service.Delays);
        Assert.DoesNotContain(harness.Logger.Entries, entry => entry.Message.Contains("internal-host", StringComparison.Ordinal));
    }

    [Fact]
    public async Task ShutdownEndsTheConnectionAndLeavesTheStreamDisconnected()
    {
        var factory = new FakeConnectionFactory();
        factory.Enqueue(new FakeConnection(factory.Idle, Changed));
        var harness = new Harness(factory);

        await harness.RunUntilIdleAsync();

        Assert.True(harness.Service.ExecuteTask!.IsCompletedSuccessfully);
        Assert.Equal(1, factory.DisposedConnections);
        Assert.Equal(BackendEventStreamState.Disconnected, harness.Status.State);
        Assert.Equal(
            new[] { SignalStreamUpdates.StreamConnected, SignalStreamUpdates.SignalsChanged },
            harness.Publisher.Updates.Select(update => update.Type));
    }

    private sealed class Harness
    {
        public Harness(FakeConnectionFactory factory, bool enabled = true)
        {
            var options = Options.Create(new BackendEventsOptions { Enabled = enabled, Token = enabled ? Token : null });
            Status = new BackendEventStreamStatus(options);
            Service = new RecordingStreamService(
                options,
                Options.Create(new BackendOptions { BaseUrl = new Uri("http://backend:8000/prefix/") }),
                factory,
                Status,
                Publisher,
                Logger);
            Factory = factory;
        }

        public FakeConnectionFactory Factory { get; }

        public BackendEventStreamStatus Status { get; }

        public RecordingPublisher Publisher { get; } = new();

        public CapturingLogger<BackendEventStreamService> Logger { get; } = new();

        public RecordingStreamService Service { get; }

        public async Task RunUntilIdleAsync()
        {
            await Service.StartAsync(CancellationToken.None);
            await Factory.Idle.Task.WaitAsync(TimeSpan.FromSeconds(10));
            await Service.StopAsync(CancellationToken.None).WaitAsync(TimeSpan.FromSeconds(10));
        }
    }

    private sealed class RecordingStreamService(
        IOptions<BackendEventsOptions> options,
        IOptions<BackendOptions> backendOptions,
        IBackendEventConnectionFactory connectionFactory,
        BackendEventStreamStatus status,
        IRealtimeUpdatePublisher publisher,
        CapturingLogger<BackendEventStreamService> logger)
        : BackendEventStreamService(options, backendOptions, connectionFactory, status, publisher, TimeProvider.System, logger)
    {
        public ConcurrentQueue<TimeSpan> Delays { get; } = new();

        protected override Task DelayAsync(TimeSpan delay, CancellationToken cancellationToken)
        {
            Delays.Enqueue(delay);
            return Task.CompletedTask;
        }
    }

    private sealed class RecordingPublisher : IRealtimeUpdatePublisher
    {
        public ConcurrentQueue<RealtimeUpdate> Updates { get; } = new();

        public Task PublishAsync(RealtimeUpdate update, CancellationToken cancellationToken = default)
        {
            Updates.Enqueue(update);
            return Task.CompletedTask;
        }
    }

    /// <summary>Hands out scripted connections; once exhausted, connecting blocks until shutdown.</summary>
    private sealed class FakeConnectionFactory : IBackendEventConnectionFactory
    {
        private readonly ConcurrentQueue<Func<IBackendEventConnection>> _script = new();
        private int _disposed;

        public TaskCompletionSource Idle { get; } = new(TaskCreationOptions.RunContinuationsAsynchronously);

        public ConcurrentQueue<Uri> Endpoints { get; } = new();

        public ConcurrentQueue<string> Tokens { get; } = new();

        public ConcurrentQueue<int> MaxMessageBytes { get; } = new();

        public int DisposedConnections => Volatile.Read(ref _disposed);

        public void Enqueue(FakeConnection connection)
        {
            connection.Owner = this;
            _script.Enqueue(() => connection);
        }

        public void EnqueueFailure(Exception exception) => _script.Enqueue(() => throw exception);

        public void OnDisposed() => Interlocked.Increment(ref _disposed);

        public async Task<IBackendEventConnection> ConnectAsync(Uri endpoint, string token, CancellationToken cancellationToken)
        {
            Endpoints.Enqueue(endpoint);
            Tokens.Enqueue(token);
            if (_script.TryDequeue(out var next))
            {
                return next();
            }

            Idle.TrySetResult();
            await Task.Delay(Timeout.Infinite, cancellationToken);
            throw new InvalidOperationException("Unreachable.");
        }
    }

    /// <summary>Returns scripted messages (null = server close, exception = failure); then blocks until cancelled.</summary>
    private sealed class FakeConnection(TaskCompletionSource idle, params object?[] script) : IBackendEventConnection
    {
        private readonly Queue<object?> _script = new(script);

        public FakeConnectionFactory? Owner { get; set; }

        public async Task<string?> ReceiveTextAsync(int maxMessageBytes, CancellationToken cancellationToken)
        {
            Owner?.MaxMessageBytes.Enqueue(maxMessageBytes);
            if (_script.TryDequeue(out var next))
            {
                return next switch
                {
                    Exception exception => throw exception,
                    string text => text,
                    _ => null,
                };
            }

            idle.TrySetResult();
            await Task.Delay(Timeout.Infinite, cancellationToken);
            throw new InvalidOperationException("Unreachable.");
        }

        public ValueTask DisposeAsync()
        {
            Owner?.OnDisposed();
            return ValueTask.CompletedTask;
        }
    }
}
