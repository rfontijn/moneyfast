using Microsoft.Extensions.Diagnostics.HealthChecks;
using ScalpAI.Web.ApiClients;

namespace ScalpAI.Web.Health;

public sealed class BackendReadinessHealthCheck(BackendApiClient backend) : IHealthCheck
{
    public async Task<HealthCheckResult> CheckHealthAsync(
        HealthCheckContext context, CancellationToken cancellationToken = default)
    {
        var result = await backend.GetReadinessAsync(cancellationToken);
        return result.Error is { } error
            ? HealthCheckResult.Unhealthy($"Backend readiness failed: {error.Describe()}.")
            : HealthCheckResult.Healthy();
    }
}
