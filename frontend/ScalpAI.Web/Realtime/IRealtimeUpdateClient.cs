using ScalpAI.Web.Models;

namespace ScalpAI.Web.Realtime;

/// <summary>Strongly typed SignalR client contract for <see cref="RealtimeUpdatesHub"/>.</summary>
public interface IRealtimeUpdateClient
{
    Task ReceiveUpdate(RealtimeUpdate update);
}
