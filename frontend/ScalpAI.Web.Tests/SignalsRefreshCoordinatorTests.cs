using System.Collections.Concurrent;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;
using ScalpAI.Web.Realtime;
using ScalpAI.Web.Services;

namespace ScalpAI.Web.Tests;

public sealed class SignalsRefreshCoordinatorTests
{
    private static readonly TimeSpan Timeout = TimeSpan.FromSeconds(10);
    private static readonly DateTimeOffset Now = new(2026, 1, 5, 10, 2, 0, TimeSpan.Zero);

    [Fact]
    public async Task InvalidationImmediatelyMarksTheSnapshotAsLastKnownUntilAFreshFetchCompletes()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Connected);
        var fetcher = new ControlledFetcher();
        await using var coordinator = Create(fetcher, status);

        coordinator.RequestRefresh();
        var initial = await fetcher.NextCallAsync();
        initial.Complete(Success("initial"));
        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, IsCurrent: true });

        coordinator.Handle(Update(SignalStreamUpdates.SignalsChanged));

        Assert.False(coordinator.State.IsCurrent);
        Assert.Equal("initial", coordinator.State.Snapshot!.StrategyVersion);
        var refresh = await fetcher.NextCallAsync();
        Assert.False(coordinator.State.IsCurrent);

        coordinator.Handle(Update(SignalStreamUpdates.SignalsChanged));
        refresh.Complete(Success("invalidated"));
        var followUp = await fetcher.NextCallAsync();

        Assert.False(coordinator.State.IsCurrent);
        Assert.Equal("invalidated", coordinator.State.Snapshot!.StrategyVersion);

        followUp.Complete(Success("current"));
        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, Snapshot.StrategyVersion: "current" });

        Assert.True(coordinator.State.IsCurrent);
    }

    [Fact]
    public async Task OverlappingInvalidationsCoalesceIntoOneFollowUpFetch()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Connected);
        var fetcher = new ControlledFetcher();
        await using var coordinator = Create(fetcher, status);

        coordinator.RequestRefresh();
        var first = await fetcher.NextCallAsync();
        coordinator.Handle(Update(SignalStreamUpdates.SignalsChanged));
        coordinator.Handle(Update(SignalStreamUpdates.SignalsChanged));
        coordinator.RequestRefresh();
        first.Complete(Success("first"));

        var second = await fetcher.NextCallAsync();
        second.Complete(Success("second"));
        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, Snapshot.StrategyVersion: "second" });

        Assert.Equal(2, fetcher.Calls);
        Assert.Equal(1, fetcher.MaxConcurrency);
        Assert.True(coordinator.State.IsCurrent);
        Assert.Equal(Now, coordinator.State.VerifiedAt);
    }

    [Fact]
    public async Task AFetchThatStartedBeforeTheStreamWasLostIsOnlyLastKnown()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Connected);
        var fetcher = new ControlledFetcher();
        await using var coordinator = Create(fetcher, status);

        coordinator.RequestRefresh();
        var call = await fetcher.NextCallAsync();
        status.State = BackendEventStreamState.Disconnected;
        coordinator.Handle(Update(SignalStreamUpdates.StreamDisconnected));
        call.Complete(Success("loaded"));
        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, Snapshot: not null });

        Assert.False(coordinator.State.IsCurrent);
        Assert.Equal(BackendEventStreamState.Disconnected, coordinator.State.StreamState);
    }

    [Fact]
    public async Task LosingTheStreamMarksTheVisibleSnapshotAsLastKnown()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Connected);
        var fetcher = new ControlledFetcher(_ => Success("loaded"));
        await using var coordinator = Create(fetcher, status);

        coordinator.RequestRefresh();
        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, IsCurrent: true });
        status.State = BackendEventStreamState.Disconnected;
        coordinator.Handle(Update(SignalStreamUpdates.StreamDisconnected));

        Assert.False(coordinator.State.IsCurrent);
        Assert.Equal("loaded", coordinator.State.Snapshot!.StrategyVersion);
    }

    [Fact]
    public async Task AFailedRefreshKeepsTheSnapshotAsLastKnownAndManualRefreshVerifiesAgain()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Disabled);
        var delays = new RecordingDelay();
        var fetcher = new ControlledFetcher(call => call switch
        {
            1 => Success("first"),
            2 => Failure(BackendApiErrorKind.Timeout),
            _ => Success("third"),
        });
        await using var coordinator = Create(fetcher, status, delays);

        coordinator.RequestRefresh();
        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, Snapshot: not null });
        coordinator.RequestRefresh();
        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, LastError: not null });

        Assert.False(coordinator.State.IsCurrent);
        Assert.Equal("first", coordinator.State.Snapshot!.StrategyVersion);
        Assert.Equal(BackendApiErrorKind.Timeout, coordinator.State.LastError!.Kind);
        await Task.Delay(100);
        Assert.Equal(2, fetcher.Calls);
        Assert.Empty(delays.Requested);

        coordinator.RequestRefresh();
        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, Snapshot.StrategyVersion: "third" });

        Assert.True(coordinator.State.IsCurrent);
        Assert.Null(coordinator.State.LastError);
    }

    [Fact]
    public async Task RetriesAreBoundedAndOnlyWhileTheStreamIsConnected()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Connected);
        var delays = new RecordingDelay();
        var fetcher = new ControlledFetcher(_ => Failure(BackendApiErrorKind.ConnectionFailed));
        TimeSpan[] retryDelays = [TimeSpan.FromSeconds(1), TimeSpan.FromSeconds(2), TimeSpan.FromSeconds(3)];
        await using var coordinator = Create(fetcher, status, delays, retryDelays);

        coordinator.RequestRefresh();
        await WaitUntilAsync(() => fetcher.Calls == 4 && !coordinator.State.IsLoading);
        await Task.Delay(100);

        Assert.Equal(4, fetcher.Calls);
        Assert.Equal(retryDelays, delays.Requested);
        Assert.False(coordinator.State.IsCurrent);
        Assert.Null(coordinator.State.Snapshot);
    }

    [Fact]
    public async Task APendingRetryIsDroppedWhenTheStreamIsLost()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Connected);
        var delays = new RecordingDelay(block: true);
        var fetcher = new ControlledFetcher(_ => Failure(BackendApiErrorKind.ConnectionFailed));
        await using var coordinator = Create(fetcher, status, delays);

        coordinator.RequestRefresh();
        await WaitUntilAsync(() => delays.Requested.Count == 1);
        status.State = BackendEventStreamState.Disconnected;
        coordinator.Handle(Update(SignalStreamUpdates.StreamDisconnected));
        await WaitUntilAsync(() => delays.Cancelled == 1);
        await Task.Delay(100);

        Assert.Equal(1, fetcher.Calls);
    }

    [Fact]
    public async Task AConnectedEventUpdatesTheStatusWithoutFetching()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Connecting);
        var fetcher = new ControlledFetcher(_ => Success("loaded"));
        await using var coordinator = Create(fetcher, status);

        status.State = BackendEventStreamState.Connected;
        coordinator.Handle(Update(SignalStreamUpdates.StreamConnected));
        coordinator.Handle(Update("unrelated.event"));

        Assert.Equal(BackendEventStreamState.Connected, coordinator.State.StreamState);
        await Task.Delay(100);
        Assert.Equal(0, fetcher.Calls);
    }

    [Fact]
    public async Task UiCallbackFailuresDoNotStopRefreshing()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Disabled);
        var fetcher = new ControlledFetcher(_ => Success("loaded"));
        await using var coordinator = new SignalsRefreshCoordinator(
            fetcher.FetchAsync, () => throw new InvalidOperationException("render failed"), status, new ManualTimeProvider(Now));

        coordinator.RequestRefresh();

        await WaitUntilAsync(() => coordinator.State is { IsLoading: false, IsCurrent: true });
    }

    [Fact]
    public async Task DisposeCancelsTheInFlightFetchAndStopsFurtherWork()
    {
        var status = new FakeStreamStatus(BackendEventStreamState.Connected);
        var fetcher = new ControlledFetcher();
        var notifications = 0;
        var coordinator = new SignalsRefreshCoordinator(
            fetcher.FetchAsync,
            () =>
            {
                Interlocked.Increment(ref notifications);
                return Task.CompletedTask;
            },
            status,
            new ManualTimeProvider(Now));

        coordinator.RequestRefresh();
        var call = await fetcher.NextCallAsync();
        await coordinator.DisposeAsync().AsTask().WaitAsync(Timeout);
        var notificationsAtDispose = Volatile.Read(ref notifications);

        Assert.True(call.Token.IsCancellationRequested);
        coordinator.RequestRefresh();
        coordinator.Handle(Update(SignalStreamUpdates.SignalsChanged));
        await Task.Delay(100);
        Assert.Equal(1, fetcher.Calls);
        Assert.Equal(notificationsAtDispose, Volatile.Read(ref notifications));
    }

    private static SignalsRefreshCoordinator Create(
        ControlledFetcher fetcher,
        IBackendEventStreamStatus status,
        RecordingDelay? delay = null,
        IReadOnlyList<TimeSpan>? retryDelays = null) =>
        new(
            fetcher.FetchAsync,
            () => Task.CompletedTask,
            status,
            new ManualTimeProvider(Now),
            retryDelays,
            (delay ?? new RecordingDelay()).DelayAsync);

    private static RealtimeUpdate Update(string type) => new(type, "message", Now, SignalStreamUpdates.Source);

    private static BackendApiResult<LatestSignalsResponse> Success(string marker) =>
        BackendApiResult<LatestSignalsResponse>.Success(new LatestSignalsResponse
        {
            ScanId = Guid.NewGuid(),
            AsOf = Now,
            CheckedAt = Now,
            StrategyId = "ema_trend_rsi",
            // The version field carries a marker so tests can tell snapshots apart.
            StrategyVersion = marker,
            Items = [],
        });

    private static BackendApiResult<LatestSignalsResponse> Failure(BackendApiErrorKind kind) =>
        BackendApiResult<LatestSignalsResponse>.Failure(new BackendApiError(kind));

    private static async Task WaitUntilAsync(Func<bool> condition)
    {
        var deadline = DateTime.UtcNow + Timeout;
        while (!condition())
        {
            Assert.True(DateTime.UtcNow < deadline, "Condition was not reached in time.");
            await Task.Delay(10);
        }
    }

    private sealed class FakeStreamStatus(BackendEventStreamState state) : IBackendEventStreamStatus
    {
        private int _state = (int)state;

        public BackendEventStreamState State
        {
            get => (BackendEventStreamState)Volatile.Read(ref _state);
            set => Volatile.Write(ref _state, (int)value);
        }
    }

    private sealed class RecordingDelay(bool block = false)
    {
        private int _cancelled;

        public ConcurrentQueue<TimeSpan> Requested { get; } = new();

        public int Cancelled => Volatile.Read(ref _cancelled);

        public async Task DelayAsync(TimeSpan delay, CancellationToken cancellationToken)
        {
            Requested.Enqueue(delay);
            await Task.Yield();
            if (!block)
            {
                return;
            }

            try
            {
                await Task.Delay(System.Threading.Timeout.Infinite, cancellationToken);
            }
            catch (OperationCanceledException)
            {
                Interlocked.Increment(ref _cancelled);
                throw;
            }
        }
    }

    /// <summary>
    /// Records calls and concurrency. Without a responder, each call waits until the test completes it.
    /// </summary>
    private sealed class ControlledFetcher(Func<int, BackendApiResult<LatestSignalsResponse>>? respond = null)
    {
        private readonly ConcurrentQueue<PendingCall> _calls = new();
        private readonly SemaphoreSlim _started = new(0);
        private int _count;
        private int _active;
        private int _maxConcurrency;

        public int Calls => Volatile.Read(ref _count);

        public int MaxConcurrency => Volatile.Read(ref _maxConcurrency);

        public async Task<PendingCall> NextCallAsync()
        {
            Assert.True(await _started.WaitAsync(Timeout), "Expected a fetch.");
            Assert.True(_calls.TryDequeue(out var call));
            return call;
        }

        public async Task<BackendApiResult<LatestSignalsResponse>> FetchAsync(CancellationToken cancellationToken)
        {
            var number = Interlocked.Increment(ref _count);
            var active = Interlocked.Increment(ref _active);
            InterlockedMax(ref _maxConcurrency, active);
            try
            {
                if (respond is not null)
                {
                    await Task.Yield();
                    return respond(number);
                }

                var call = new PendingCall(cancellationToken);
                _calls.Enqueue(call);
                _started.Release();
                return await call.Result.WaitAsync(cancellationToken);
            }
            finally
            {
                Interlocked.Decrement(ref _active);
            }
        }

        private static void InterlockedMax(ref int target, int value)
        {
            int current;
            while ((current = Volatile.Read(ref target)) < value &&
                   Interlocked.CompareExchange(ref target, value, current) != current)
            {
            }
        }
    }

    private sealed class PendingCall(CancellationToken token)
    {
        private readonly TaskCompletionSource<BackendApiResult<LatestSignalsResponse>> _result =
            new(TaskCreationOptions.RunContinuationsAsynchronously);

        public CancellationToken Token { get; } = token;

        public Task<BackendApiResult<LatestSignalsResponse>> Result => _result.Task;

        public void Complete(BackendApiResult<LatestSignalsResponse> result) => _result.SetResult(result);
    }
}
