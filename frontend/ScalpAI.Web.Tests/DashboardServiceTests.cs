using System.Net;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;
using ScalpAI.Web.Services;

namespace ScalpAI.Web.Tests;

public sealed class DashboardServiceTests
{
    private static readonly DateTimeOffset Start = new(2026, 1, 2, 3, 4, 5, TimeSpan.Zero);

    [Fact]
    public async Task ReportsHealthyBackendAndDatabase()
    {
        var backend = new BackendBehavior();
        var (service, _) = CreateService(backend);

        var status = await service.GetSystemStatusAsync(CancellationToken.None);

        Assert.Equal(ComponentState.Healthy, status.Backend.State);
        Assert.Equal(ComponentState.Healthy, status.Database.State);
        Assert.True(status.IsHealthy);
        Assert.Equal("Development", status.Environment);
        Assert.Equal(Start, status.CheckedAt);
        Assert.Equal(Start, status.LastSuccessfulCheckAt);
    }

    [Fact]
    public async Task ReportsDatabaseUnavailableWhenReadinessReturns503()
    {
        var backend = new BackendBehavior { ReadyStatus = HttpStatusCode.ServiceUnavailable };
        var (service, _) = CreateService(backend);

        var status = await service.GetSystemStatusAsync(CancellationToken.None);

        Assert.Equal(ComponentState.Healthy, status.Backend.State);
        Assert.Equal(new ComponentStatus(ComponentState.Unavailable, "Database unavailable"), status.Database);
        Assert.False(status.IsHealthy);
        Assert.Null(status.LastSuccessfulCheckAt);
    }

    [Fact]
    public async Task ReportsDatabaseUnknownWhenBackendIsUnreachable()
    {
        var backend = new BackendBehavior { Unreachable = true };
        var (service, _) = CreateService(backend);

        var status = await service.GetSystemStatusAsync(CancellationToken.None);

        Assert.Equal(new ComponentStatus(ComponentState.Unavailable, "Backend unreachable"), status.Backend);
        Assert.Equal(ComponentState.Unknown, status.Database.State);
        Assert.Null(status.LastSuccessfulCheckAt);
    }

    [Fact]
    public async Task KeepsLastSuccessfulCheckWhenBackendBecomesUnavailable()
    {
        var backend = new BackendBehavior();
        var (service, time) = CreateService(backend);
        await service.GetSystemStatusAsync(CancellationToken.None);

        backend.Unreachable = true;
        time.Now = Start.AddMinutes(1);
        var status = await service.GetSystemStatusAsync(CancellationToken.None);

        Assert.Equal(ComponentState.Unavailable, status.Backend.State);
        Assert.Equal(Start.AddMinutes(1), status.CheckedAt);
        Assert.Equal(Start, status.LastSuccessfulCheckAt);
    }

    private static (DashboardService Service, ManualTimeProvider Time) CreateService(BackendBehavior backend)
    {
        var handler = new StubHttpHandler((request, _) => backend.Respond(request.RequestUri!.AbsolutePath));
        var client = new BackendApiClient(
            new HttpClient(handler) { BaseAddress = new Uri("http://backend:8000/") },
            new CapturingLogger<BackendApiClient>());
        var time = new ManualTimeProvider(Start);
        return (new DashboardService(client, new StubHostEnvironment("Development"), time), time);
    }

    private sealed class BackendBehavior
    {
        public bool Unreachable { get; set; }

        public HttpStatusCode ReadyStatus { get; set; } = HttpStatusCode.OK;

        public Task<HttpResponseMessage> Respond(string path)
        {
            if (Unreachable)
            {
                return Task.FromException<HttpResponseMessage>(new HttpRequestException("connection refused"));
            }

            var status = path.EndsWith("/ready", StringComparison.Ordinal) ? ReadyStatus : HttpStatusCode.OK;
            var body = status == HttpStatusCode.OK ? """{"status":"ok"}""" : """{"detail":"Database unavailable"}""";
            return Task.FromResult(StubHttpHandler.JsonResponse(status, body));
        }
    }
}
