using Microsoft.AspNetCore.SignalR;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Logging;
using ScalpAI.Web.Models;
using ScalpAI.Web.Realtime;
using ScalpAI.Web.Services;

namespace ScalpAI.Web.Tests;

public sealed class RealtimeUpdateServiceTests : IDisposable
{
    private static readonly RealtimeUpdate Update =
        new(RealtimeUpdate.TestEventType, "hello", new DateTimeOffset(2026, 1, 1, 0, 0, 0, TimeSpan.Zero), "test");

    private readonly ServiceProvider _services;
    private readonly CapturingLogger<RealtimeUpdateService> _logger = new();
    private readonly RealtimeUpdateService _service;

    public RealtimeUpdateServiceTests()
    {
        _services = new ServiceCollection().AddLogging().AddSignalR().Services.BuildServiceProvider();
        _service = new RealtimeUpdateService(
            _services.GetRequiredService<IHubContext<RealtimeUpdatesHub, IRealtimeUpdateClient>>(), _logger);
    }

    [Fact]
    public async Task DeliversPublishedUpdatesToSubscribers()
    {
        var first = new List<RealtimeUpdate>();
        var second = new List<RealtimeUpdate>();
        using var a = _service.Subscribe(update => { first.Add(update); return Task.CompletedTask; });
        using var b = _service.Subscribe(update => { second.Add(update); return Task.CompletedTask; });

        await _service.PublishAsync(Update);

        Assert.Equal([Update], first);
        Assert.Equal([Update], second);
    }

    [Fact]
    public async Task StopsDeliveringAfterUnsubscribe()
    {
        var received = 0;
        var subscription = _service.Subscribe(_ => { received++; return Task.CompletedTask; });

        await _service.PublishAsync(Update);
        subscription.Dispose();
        subscription.Dispose();
        await _service.PublishAsync(Update);

        Assert.Equal(1, received);
    }

    [Fact]
    public async Task IsolatesFailingSubscribers()
    {
        var received = new List<RealtimeUpdate>();
        using var failing = _service.Subscribe(_ => throw new ObjectDisposedException("circuit-secret"));
        using var healthy = _service.Subscribe(update => { received.Add(update); return Task.CompletedTask; });

        await _service.PublishAsync(Update);

        Assert.Equal([Update], received);
        Assert.Contains(_logger.Entries, entry => entry.Level == LogLevel.Warning && entry.Message.Contains("ObjectDisposedException"));
        Assert.DoesNotContain(_logger.Entries, entry => entry.Message.Contains("circuit-secret"));
    }

    public void Dispose() => _services.Dispose();
}
