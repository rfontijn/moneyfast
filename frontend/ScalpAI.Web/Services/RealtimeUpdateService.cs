using Microsoft.AspNetCore.SignalR;
using ScalpAI.Web.Models;
using ScalpAI.Web.Realtime;

namespace ScalpAI.Web.Services;

public interface IRealtimeUpdatePublisher
{
    Task PublishAsync(RealtimeUpdate update, CancellationToken cancellationToken = default);
}

public interface IRealtimeUpdateSubscriber
{
    /// <summary>Registers an in-process handler. Dispose the returned value to unsubscribe.</summary>
    IDisposable Subscribe(Func<RealtimeUpdate, Task> handler);
}

/// <summary>
/// Fans realtime updates out to SignalR hub clients and to in-process subscribers such as
/// interactive server components, which already reach the browser over their Blazor circuit.
/// </summary>
public sealed partial class RealtimeUpdateService(
    IHubContext<RealtimeUpdatesHub, IRealtimeUpdateClient> hubContext,
    ILogger<RealtimeUpdateService> logger) : IRealtimeUpdatePublisher, IRealtimeUpdateSubscriber
{
    private readonly Lock _gate = new();
    private readonly List<Func<RealtimeUpdate, Task>> _handlers = [];

    public IDisposable Subscribe(Func<RealtimeUpdate, Task> handler)
    {
        ArgumentNullException.ThrowIfNull(handler);
        lock (_gate)
        {
            _handlers.Add(handler);
        }

        return new Subscription(this, handler);
    }

    public async Task PublishAsync(RealtimeUpdate update, CancellationToken cancellationToken = default)
    {
        ArgumentNullException.ThrowIfNull(update);
        Func<RealtimeUpdate, Task>[] handlers;
        lock (_gate)
        {
            handlers = [.. _handlers];
        }

        LogPublishing(update.Type, update.Source, handlers.Length);
        await hubContext.Clients.All.ReceiveUpdate(update).WaitAsync(cancellationToken);

        foreach (var handler in handlers)
        {
            try
            {
                await handler(update);
            }
            catch (Exception exception)
            {
                // A failing subscriber (for example a disconnected circuit) must not block the others.
                LogSubscriberFailed(update.Type, exception.GetType().Name);
            }
        }
    }

    private void Unsubscribe(Func<RealtimeUpdate, Task> handler)
    {
        lock (_gate)
        {
            _handlers.Remove(handler);
        }
    }

    [LoggerMessage(EventId = 2000, Level = LogLevel.Information,
        Message = "Publishing realtime update {UpdateType} from {Source} to {SubscriberCount} in-process subscribers")]
    private partial void LogPublishing(string updateType, string source, int subscriberCount);

    [LoggerMessage(EventId = 2001, Level = LogLevel.Warning,
        Message = "Realtime subscriber failed while handling {UpdateType} ({ErrorType})")]
    private partial void LogSubscriberFailed(string updateType, string errorType);

    private sealed class Subscription(RealtimeUpdateService owner, Func<RealtimeUpdate, Task> handler) : IDisposable
    {
        private int _disposed;

        public void Dispose()
        {
            if (Interlocked.Exchange(ref _disposed, 1) == 0)
            {
                owner.Unsubscribe(handler);
            }
        }
    }
}
