using Microsoft.Extensions.Options;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Models;
using ScalpAI.Web.Services;

namespace ScalpAI.Web.Realtime;

public static class RealtimeEndpoints
{
    public const string TestEventPath = "/realtime/test-events";

    public static RealtimeUpdate CreateTestEvent(TimeProvider timeProvider, string source) =>
        new(RealtimeUpdate.TestEventType, "Realtime pipeline test event", timeProvider.GetUtcNow(), source);

    public static IEndpointRouteBuilder MapRealtimeEndpoints(this IEndpointRouteBuilder endpoints)
    {
        endpoints.MapHub<RealtimeUpdatesHub>(RealtimeUpdatesHub.Path);

        var options = endpoints.ServiceProvider.GetRequiredService<IOptions<RealtimeOptions>>().Value;
        if (options.EnableTestEvents)
        {
            endpoints.MapPost(TestEventPath, async (
                IRealtimeUpdatePublisher publisher, TimeProvider timeProvider, CancellationToken cancellationToken) =>
            {
                var update = CreateTestEvent(timeProvider, "test-endpoint");
                await publisher.PublishAsync(update, cancellationToken);
                return Results.Accepted(value: update);
            });
        }

        return endpoints;
    }
}
