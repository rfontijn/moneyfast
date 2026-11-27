using System.Net;
using Microsoft.Extensions.Diagnostics.HealthChecks;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Health;

namespace ScalpAI.Web.Tests;

public sealed class BackendReadinessHealthCheckTests
{
    [Theory]
    [InlineData(HttpStatusCode.OK, HealthStatus.Healthy)]
    [InlineData(HttpStatusCode.ServiceUnavailable, HealthStatus.Unhealthy)]
    public async Task ReportsBackendReadiness(HttpStatusCode status, HealthStatus expected)
    {
        using var handler = StubHttpHandler.Json(status, """{"status":"ok"}""");

        var result = await CreateCheck(handler).CheckHealthAsync(new HealthCheckContext());

        Assert.Equal(expected, result.Status);
        Assert.Equal(new Uri("http://backend:8000/api/v1/health/ready"), Assert.Single(handler.RequestUris));
    }

    [Fact]
    public async Task ReportsConnectionFailureWithoutExposingException()
    {
        using var handler = new StubHttpHandler((_, _) =>
            Task.FromException<HttpResponseMessage>(new HttpRequestException("sensitive-value")));

        var result = await CreateCheck(handler).CheckHealthAsync(new HealthCheckContext());

        Assert.Equal(HealthStatus.Unhealthy, result.Status);
        Assert.Contains("unreachable", result.Description);
        Assert.DoesNotContain("sensitive-value", result.Description);
    }

    [Fact]
    public async Task ReportsTimeout()
    {
        using var handler = new StubHttpHandler((_, _) =>
            Task.FromException<HttpResponseMessage>(new OperationCanceledException()));

        var result = await CreateCheck(handler).CheckHealthAsync(new HealthCheckContext());

        Assert.Equal(HealthStatus.Unhealthy, result.Status);
        Assert.Contains("timed out", result.Description);
    }

    [Fact]
    public async Task PropagatesCallerCancellation()
    {
        using var handler = new StubHttpHandler((_, token) => Task.FromCanceled<HttpResponseMessage>(token));
        using var cancellation = new CancellationTokenSource();
        await cancellation.CancelAsync();

        await Assert.ThrowsAnyAsync<OperationCanceledException>(
            () => CreateCheck(handler).CheckHealthAsync(new HealthCheckContext(), cancellation.Token));
    }

    private static BackendReadinessHealthCheck CreateCheck(HttpMessageHandler handler) =>
        new(new BackendApiClient(
            new HttpClient(handler, disposeHandler: false) { BaseAddress = new Uri("http://backend:8000/") },
            new CapturingLogger<BackendApiClient>()));
}
