using System.Net;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Http.Connections;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.SignalR.Client;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;
using ScalpAI.Web.Realtime;
using ScalpAI.Web.Services;

namespace ScalpAI.Web.Tests;

public sealed class WebApplicationTests
{
    [Fact]
    public async Task StartsAndReportsLivenessWithoutCallingBackend()
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.ServiceUnavailable, "{}");
        await using var factory = CreateFactory(backend);
        using var client = factory.CreateClient();

        using var response = await client.GetAsync("/health/live");

        Assert.Equal(HttpStatusCode.OK, response.StatusCode);
        Assert.Empty(backend.RequestUris);
    }

    [Theory]
    [InlineData(HttpStatusCode.OK, HttpStatusCode.OK)]
    [InlineData(HttpStatusCode.ServiceUnavailable, HttpStatusCode.ServiceUnavailable)]
    public async Task ReadinessReflectsBackendReadiness(HttpStatusCode backendStatus, HttpStatusCode expected)
    {
        using var backend = StubHttpHandler.Json(backendStatus, """{"status":"ok"}""");
        await using var factory = CreateFactory(backend);
        using var client = factory.CreateClient();

        using var response = await client.GetAsync("/health/ready");

        Assert.Equal(expected, response.StatusCode);
        Assert.Equal(new Uri("http://backend.test/api/v1/health/ready"), Assert.Single(backend.RequestUris));
    }

    [Fact]
    public async Task HubClientReceivesTestEvent()
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.OK, """{"status":"ok"}""");
        await using var factory = CreateFactory(backend);
        var server = factory.Server;
        await using var connection = new HubConnectionBuilder()
            .WithUrl(new Uri(server.BaseAddress, RealtimeUpdatesHub.Path), options =>
            {
                options.Transports = HttpTransportType.LongPolling;
                options.HttpMessageHandlerFactory = _ => server.CreateHandler();
            })
            .Build();
        var received = new TaskCompletionSource<RealtimeUpdate>(TaskCreationOptions.RunContinuationsAsynchronously);
        connection.On<RealtimeUpdate>(nameof(IRealtimeUpdateClient.ReceiveUpdate), update => received.TrySetResult(update));
        await connection.StartAsync();
        using var client = factory.CreateClient();

        using var response = await client.PostAsync(RealtimeEndpoints.TestEventPath, content: null);
        var update = await received.Task.WaitAsync(TimeSpan.FromSeconds(10));

        Assert.Equal(HttpStatusCode.Accepted, response.StatusCode);
        Assert.Equal(RealtimeUpdate.TestEventType, update.Type);
        Assert.Equal("test-endpoint", update.Source);
    }

    [Theory]
    [InlineData("Development", true)]
    [InlineData("Production", false)]
    public async Task MapsTestEventEndpointOnlyWhenEnabled(string environment, bool expected)
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.OK, """{"status":"ok"}""");
        await using var factory = CreateFactory(backend, environment);
        using var client = factory.CreateClient();
        var endpoints = factory.Services.GetRequiredService<EndpointDataSource>().Endpoints;
        var received = 0;
        using var subscription = factory.Services.GetRequiredService<IRealtimeUpdateSubscriber>()
            .Subscribe(_ => { Interlocked.Increment(ref received); return Task.CompletedTask; });

        using var response = await client.PostAsync(RealtimeEndpoints.TestEventPath, content: null);

        var mapped = endpoints.OfType<RouteEndpoint>()
            .Any(endpoint => endpoint.RoutePattern.RawText == RealtimeEndpoints.TestEventPath);
        Assert.Equal(expected, mapped);
        Assert.Equal(expected, response.StatusCode == HttpStatusCode.Accepted);
        Assert.Equal(expected ? 1 : 0, received);
    }

    [Theory]
    [InlineData("ftp://backend:8000/")]
    [InlineData("backend:8000")]
    [InlineData("")]
    public async Task RejectsInvalidBackendBaseUrlAtStartup(string baseUrl)
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.OK, "{}");
        await using var factory = CreateFactory(backend, baseUrl: baseUrl);

        var exception = Assert.ThrowsAny<Exception>(() => factory.CreateClient());

        Assert.IsAssignableFrom<OptionsValidationException>(exception.GetBaseException());
    }

    private static WebApplicationFactory<Program> CreateFactory(
        HttpMessageHandler backend, string environment = "Development", string baseUrl = "http://backend.test/") =>
        new WebApplicationFactory<Program>().WithWebHostBuilder(builder =>
        {
            builder.UseEnvironment(environment);
            builder.UseSetting("Backend:BaseUrl", baseUrl);
            builder.ConfigureTestServices(services => services
                .AddHttpClient<BackendApiClient>()
                .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(backend)));
        });

    private sealed class NonDisposingHandler(HttpMessageHandler inner) : DelegatingHandler(inner)
    {
        protected override void Dispose(bool disposing)
        {
        }
    }
}
