using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Services;

/// <summary>
/// Builds the dashboard's system status from backend health endpoints. Scoped per Blazor circuit,
/// so the last successful check time is tracked per connected user session.
/// </summary>
public sealed class DashboardService(BackendApiClient backend, IHostEnvironment environment, TimeProvider timeProvider)
{
    private DateTimeOffset? _lastSuccessfulCheckAt;

    public async Task<SystemStatusSnapshot> GetSystemStatusAsync(CancellationToken cancellationToken)
    {
        var liveness = backend.GetLivenessAsync(cancellationToken);
        var readiness = backend.GetReadinessAsync(cancellationToken);
        await Task.WhenAll(liveness, readiness);

        var backendStatus = liveness.Result.Error is { } liveError
            ? new ComponentStatus(ComponentState.Unavailable, liveError.Describe())
            : new ComponentStatus(ComponentState.Healthy, "Connected");

        // Readiness reflects the database only when the backend process itself is reachable.
        var databaseStatus = (backendStatus.State, readiness.Result.Error) switch
        {
            (ComponentState.Unavailable, _) => new ComponentStatus(ComponentState.Unknown, "Backend unavailable"),
            (_, null) => new ComponentStatus(ComponentState.Healthy, "Ready"),
            (_, { Kind: BackendApiErrorKind.UnexpectedStatus, StatusCode: 503 }) =>
                new ComponentStatus(ComponentState.Unavailable, "Database unavailable"),
            (_, { } readyError) => new ComponentStatus(ComponentState.Unavailable, readyError.Describe()),
        };

        var checkedAt = timeProvider.GetUtcNow();
        if (backendStatus.State == ComponentState.Healthy && databaseStatus.State == ComponentState.Healthy)
        {
            _lastSuccessfulCheckAt = checkedAt;
        }

        return new SystemStatusSnapshot(
            backendStatus, databaseStatus, environment.EnvironmentName, checkedAt, _lastSuccessfulCheckAt);
    }
}
