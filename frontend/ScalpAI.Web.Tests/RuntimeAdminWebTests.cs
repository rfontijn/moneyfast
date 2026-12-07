using System.Net;
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Configuration;

namespace ScalpAI.Web.Tests;

public sealed class RuntimeAdminWebTests
{
    private const string PageUrl = "/admin/runtime";
    private const string Username = "admin-operator";
    private const string Password = "test-only-password";
    private const string Token = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-";
    private const string PaperToken = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-";

    [Fact]
    public async Task DisabledByDefaultHidesPageNavigationAndClient()
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreateFactory(backend);
        using var client = CreateClient(factory);
        using var page = await client.GetAsync(PageUrl);

        Assert.Equal(HttpStatusCode.NotFound, page.StatusCode);
        Assert.True(page.Headers.CacheControl?.NoStore);
        Assert.False(factory.Services.GetRequiredService<IOptions<RuntimeAdminOptions>>().Value.Enabled);
        Assert.Null(factory.Services.GetService<RuntimeAdminApiClient>());
        Assert.DoesNotContain(factory.Services.GetRequiredService<EndpointDataSource>().Endpoints.OfType<RouteEndpoint>(),
            endpoint => string.Equals(endpoint.RoutePattern.RawText?.TrimStart('/'), "admin/runtime",
                StringComparison.OrdinalIgnoreCase));
        using var home = await client.GetAsync("/");
        Assert.DoesNotContain("href=\"admin/runtime\"", await home.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        Assert.Empty(backend.RequestUris);
    }

    [Theory]
    [InlineData(false, Token, null)]
    [InlineData(true, "", null)]
    [InlineData(true, "not-a-valid-token!", null)]
    [InlineData(true, PaperToken, null)]
    [InlineData(true, Token, Token)]
    public async Task InvalidOptionsFailAtStartupWithoutDisclosingToken(
        bool paperEnabled, string adminToken, string? eventsToken)
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreateFactory(
            backend, enabled: true, paperEnabled: paperEnabled, adminToken: adminToken, eventsToken: eventsToken);

        var error = Assert.ThrowsAny<Exception>(() => factory.CreateClient());
        var validation = Assert.IsType<OptionsValidationException>(error.GetBaseException());
        Assert.Contains("RuntimeAdmin", validation.Message, StringComparison.Ordinal);
        if (adminToken.Length > 0)
        {
            Assert.DoesNotContain(adminToken, validation.Message, StringComparison.Ordinal);
        }
        Assert.Empty(backend.RequestUris);
    }

    [Theory]
    [InlineData("http://backend.test/", null)]
    [InlineData("http://backend:8000/", null)]
    [InlineData("http://backend.example.com/", "backend")]
    [InlineData("http://10.0.0.5:8000/", "backend")]
    [InlineData("http://backend:8000/", "backend.example.com")]
    [InlineData("http://backend:8000/", "1234")]
    public async Task RejectsUntrustedPlainHttpBackendAtStartupWithoutDisclosingToken(
        string backendUrl, string? trustedHttpHost)
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreateFactory(
            backend, enabled: true, backendUrl: backendUrl, trustedHttpHost: trustedHttpHost);

        var error = Assert.ThrowsAny<Exception>(() => factory.CreateClient());
        var validation = Assert.IsType<OptionsValidationException>(error.GetBaseException());
        Assert.Contains("RuntimeAdmin requires an HTTPS Backend:BaseUrl", validation.Message, StringComparison.Ordinal);
        Assert.DoesNotContain(Token, validation.Message, StringComparison.Ordinal);
        Assert.Empty(backend.RequestUris);
    }

    [Theory]
    [InlineData("https://backend.example.com/", null)]
    [InlineData("http://localhost:8000/", null)]
    [InlineData("http://127.0.0.1:8000/", null)]
    [InlineData("http://backend:8000/", "backend")]
    [InlineData("http://BACKEND:8000/", "backend")]
    public async Task AcceptsHttpsLoopbackOrTrustedInternalHttpBackend(string backendUrl, string? trustedHttpHost)
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreateFactory(
            backend, enabled: true, backendUrl: backendUrl, trustedHttpHost: trustedHttpHost);

        using var client = factory.CreateClient();

        Assert.True(factory.Services.GetRequiredService<IOptions<RuntimeAdminOptions>>().Value.Enabled);
    }

    [Fact]
    public async Task DisabledAdminIgnoresHttpBackendTransport()
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreateFactory(backend, enabled: false, backendUrl: "http://backend.test/");

        using var client = factory.CreateClient();

        Assert.False(factory.Services.GetRequiredService<IOptions<RuntimeAdminOptions>>().Value.Enabled);
    }

    [Fact]
    public async Task RejectsHttpMissingLoginAndMissingAntiforgeryBeforeBackend()
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreateFactory(backend, enabled: true);
        using var http = CreateClient(factory, "http");
        using var https = CreateClient(factory);
        using var insecure = await http.GetAsync(PageUrl);
        using var anonymous = await https.GetAsync(PageUrl);

        Assert.Equal(HttpStatusCode.BadRequest, insecure.StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, anonymous.StatusCode);
        Assert.True(insecure.Headers.CacheControl?.NoStore);
        Assert.True(anonymous.Headers.CacheControl?.NoStore);

        await LoginAsync(https);
        using var missingToken = await https.PostAsync(PageUrl, content: null);
        Assert.Equal(HttpStatusCode.BadRequest, missingToken.StatusCode);
        Assert.True(missingToken.Headers.CacheControl?.NoStore);
        Assert.Empty(backend.RequestUris);
    }

    [Theory]
    [InlineData(true)]
    [InlineData(false)]
    public async Task RendersActualStatesAndOnlyOffersApplicableActions(bool available)
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.OK, RuntimeJson(available));
        await using var factory = CreateFactory(backend, enabled: true);
        using var client = CreateClient(factory);
        using var home = await client.GetAsync("/");
        Assert.Contains("href=\"admin/runtime\"", await home.Content.ReadAsStringAsync(), StringComparison.Ordinal);
        await LoginAsync(client);

        using var page = await client.GetAsync(PageUrl);
        Assert.Equal(HttpStatusCode.OK, page.StatusCode);
        Assert.True(page.Headers.CacheControl?.NoStore);
        var html = await page.Content.ReadAsStringAsync();
        var finalStates = available ? new[] { "disabled", "failed" } : new[] { "disabled", "stopped" };
        foreach (var state in new[] { "starting", "running", "stopping" }.Concat(finalStates))
        {
            Assert.Contains($">{state}<", html, StringComparison.OrdinalIgnoreCase);
        }

        Assert.DoesNotContain(Token, html, StringComparison.Ordinal);
        Assert.Contains("Disabled in configuration", html, StringComparison.OrdinalIgnoreCase);
        Assert.Equal(available ? 4 : 0, Regex.Matches(html, "name=\"component_id\"").Count);
        if (!available)
        {
            Assert.Contains("unavailable", html, StringComparison.OrdinalIgnoreCase);
        }
    }

    [Theory]
    [InlineData("not_a_component", Username)]
    [InlineData("paper_trading", "invalid audit actor")]
    public async Task LocallyInvalidPostDoesNotCallBackend(string componentId, string username)
    {
        using var backend = StubHttpHandler.Json(HttpStatusCode.OK, RuntimeJson());
        await using var factory = CreateFactory(backend, enabled: true, username: username);
        using var client = CreateClient(factory);
        await LoginAsync(client, username);
        using var page = await client.GetAsync(PageUrl);
        Assert.Single(backend.RequestUris);

        using var post = await client.PostAsync(PageUrl,
            Form(await page.Content.ReadAsStringAsync(), componentId));

        Assert.Single(backend.RequestUris);
        var html = await post.Content.ReadAsStringAsync();
        Assert.Contains(componentId == "paper_trading" ? "operator name is not valid" : "requested change is invalid",
            html, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain(Token, html, StringComparison.Ordinal);
    }

    [Theory]
    [InlineData("version_conflict", "someone else")]
    [InlineData("prerequisite_disabled", "Required components are disabled: Market scanner.")]
    [InlineData("dependents_enabled", "Dependent components are still enabled: Market scanner.")]
    [InlineData("connection", "unknown")]
    public async Task PostUsesClaimAndRefreshesAfterOnePut(string outcome, string message)
    {
        var methods = new List<HttpMethod>();
        using var backend = new StubHttpHandler(async (request, cancellationToken) =>
        {
            methods.Add(request.Method);
            if (request.Method == HttpMethod.Get)
            {
                return StubHttpHandler.JsonResponse(HttpStatusCode.OK, RuntimeJson());
            }

            Assert.Equal(HttpMethod.Put, request.Method);
            Assert.Equal("/api/v1/admin/runtime/components/paper_trading", request.RequestUri!.AbsolutePath);
            using var body = JsonDocument.Parse(await request.Content!.ReadAsStringAsync(cancellationToken));
            Assert.Equal(Username, body.RootElement.GetProperty("actor").GetString());
            Assert.True(body.RootElement.GetProperty("enabled").GetBoolean());
            Assert.Equal(7L, body.RootElement.GetProperty("expected_version").GetInt64());
            if (outcome == "connection")
            {
                throw new HttpRequestException("test connection failure");
            }

            var detail = outcome == "version_conflict"
                ? $$$"""{"code":"{{{outcome}}}","current":{{{ComponentJson("paper_trading", "stopped")}}}}"""
                : $$$"""{"code":"{{{outcome}}}","components":["market_scanner"]}""";
            return StubHttpHandler.JsonResponse(HttpStatusCode.Conflict, $$"""{"detail":{{detail}}}""");
        });
        await using var factory = CreateFactory(backend, enabled: true);
        using var client = CreateClient(factory);
        await LoginAsync(client);
        using var page = await client.GetAsync(PageUrl);
        using var post = await client.PostAsync(PageUrl, Form(await page.Content.ReadAsStringAsync()));

        var html = await post.Content.ReadAsStringAsync();
        Assert.Contains(message, html, StringComparison.OrdinalIgnoreCase);
        if (outcome == "version_conflict")
        {
            Assert.Contains("actual stopped, version 7.", html, StringComparison.OrdinalIgnoreCase);
        }
        else if (outcome == "connection")
        {
            Assert.DoesNotContain("name=\"component_id\"", html, StringComparison.Ordinal);
        }

        Assert.Equal(new[] { HttpMethod.Get, HttpMethod.Put, HttpMethod.Get }, methods);
    }

    private static string RuntimeJson(bool available = true)
    {
        var components = new[]
        {
            ComponentJson("market_data_stream", "running"),
            ComponentJson("candle_aggregation", "starting"),
            ComponentJson("market_scanner", "stopping"),
            ComponentJson("signal_persistence", available ? "disabled" : "stopped", allowed: false),
            ComponentJson("paper_trading", available ? "failed" : "disabled"),
        };
        return $$"""{"desired_state_available":{{(available ? "true" : "false")}},"components":[{{string.Join(',', components)}}]}""";
    }

    private static string ComponentJson(string id, string actual, bool allowed = true) =>
        $$"""
        {"id":"{{id}}","allowed":{{(allowed ? "true" : "false")}},"desired":false,"actual":"{{actual}}",
         "requires":[],"required_by":[],"version":7,"updated_at":"2026-01-05T10:00:00Z",
         "updated_by":"fixture","error_code":{{(actual == "failed" ? "\"start_failed\"" : "null")}}}
        """;

    private static FormUrlEncodedContent Form(string html, string componentId = "paper_trading") =>
        new(new Dictionary<string, string>
        {
            ["__RequestVerificationToken"] = AntiforgeryToken(html),
            ["component_id"] = componentId,
            ["enabled"] = "true",
            ["expected_version"] = "7",
            ["actor"] = "untrusted-form-value",
        });

    private static string AntiforgeryToken(string html)
    {
        var match = Regex.Match(html,
            """<input[^>]*name="__RequestVerificationToken"[^>]*value="([^"]+)"[^>]*>""",
            RegexOptions.CultureInvariant);
        Assert.True(match.Success);
        return WebUtility.HtmlDecode(match.Groups[1].Value);
    }

    private static async Task LoginAsync(HttpClient client, string username = Username)
    {
        using var page = await client.GetAsync("/paper/login");
        using var login = await client.PostAsync("/paper/login", new FormUrlEncodedContent(
            new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = AntiforgeryToken(await page.Content.ReadAsStringAsync()),
                ["Username"] = username,
                ["Password"] = Password,
            }));
        Assert.Equal(HttpStatusCode.Redirect, login.StatusCode);
    }

    private static HttpClient CreateClient(WebApplicationFactory<Program> factory, string scheme = "https") =>
        factory.CreateClient(new WebApplicationFactoryClientOptions
        {
            BaseAddress = new Uri($"{scheme}://localhost"),
            AllowAutoRedirect = false,
            HandleCookies = true,
        });

    private static WebApplicationFactory<Program> CreateFactory(
        HttpMessageHandler backend, bool? enabled = null, bool paperEnabled = true,
        string adminToken = Token, string? eventsToken = null, string username = Username,
        string backendUrl = "https://backend.test/", string? trustedHttpHost = null)
    {
        var hash = new PasswordHasher<string>().HashPassword(username, Password);
        return new WebApplicationFactory<Program>().WithWebHostBuilder(builder =>
        {
            builder.UseEnvironment("Development");
            builder.UseSetting("Backend:BaseUrl", backendUrl);
            builder.UseSetting("PaperTrading:Enabled", paperEnabled.ToString());
            builder.UseSetting("PaperTrading:OperatorUsername", username);
            builder.UseSetting("PaperTrading:OperatorPasswordHash", hash);
            builder.UseSetting("PaperTrading:BackendOperatorToken", PaperToken);
            builder.UseSetting("BackendEvents:Enabled", "false");
            builder.UseSetting("BackendEvents:Token", eventsToken ?? "");
            if (enabled is { } value)
            {
                builder.UseSetting("RuntimeAdmin:Enabled", value.ToString());
                builder.UseSetting("RuntimeAdmin:BackendToken", adminToken);
            }

            if (trustedHttpHost is not null)
            {
                builder.UseSetting("RuntimeAdmin:TrustedHttpBackendHost", trustedHttpHost);
            }

            builder.ConfigureTestServices(services =>
            {
                services.AddHttpClient<BackendApiClient>()
                    .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(backend));
                if (enabled == true)
                {
                    services.AddHttpClient<RuntimeAdminApiClient>()
                        .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(backend));
                }
            });
        });
    }

    private sealed class NonDisposingHandler(HttpMessageHandler inner) : DelegatingHandler(inner)
    {
        protected override void Dispose(bool disposing)
        {
        }
    }
}
