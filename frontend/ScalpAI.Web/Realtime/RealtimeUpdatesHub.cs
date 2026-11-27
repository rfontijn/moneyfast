using Microsoft.AspNetCore.SignalR;

namespace ScalpAI.Web.Realtime;

/// <summary>
/// Server-to-client hub for realtime UI updates. It deliberately exposes no client-invocable methods:
/// updates originate on the server through <see cref="Services.IRealtimeUpdatePublisher"/>.
/// </summary>
public sealed class RealtimeUpdatesHub : Hub<IRealtimeUpdateClient>
{
    public const string Path = "/hubs/realtime";
}
