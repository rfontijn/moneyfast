using System.Net;
using System.Text.RegularExpressions;
using Microsoft.AspNetCore.Builder;
using Microsoft.AspNetCore.Hosting;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc.Testing;
using Microsoft.AspNetCore.Routing;
using Microsoft.AspNetCore.TestHost;
using Microsoft.Extensions.DependencyInjection;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Tests;

public sealed class PaperAuthenticationWebTests
{
    private const string Username = "paper-operator";
    private const string Password = "test-only-password";
    private const string OperatorToken = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-";
    private static readonly Guid ProposalId = Guid.Parse("00000000-0000-4000-8000-000000000019");

    [Fact]
    public async Task DisabledFeatureMapsNoPaperRoutesAndMakesNoPaperCalls()
    {
        using var paperBackend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreatePaperFactory(paperBackend, enabled: false);
        using var client = factory.CreateClient();

        using var response = await client.GetAsync("/paper/login");
        var routes = factory.Services.GetRequiredService<EndpointDataSource>().Endpoints
            .OfType<RouteEndpoint>()
            .Select(endpoint => endpoint.RoutePattern.RawText)
            .Where(pattern => pattern?.StartsWith("/paper", StringComparison.OrdinalIgnoreCase) == true);

        Assert.Empty(routes);
        Assert.Empty(paperBackend.RequestUris);
    }

    [Fact]
    public async Task MissingSessionAndAntiforgeryBlockPaperRequestsBeforeBackend()
    {
        using var paperBackend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreatePaperFactory(paperBackend, enabled: true);
        using var client = CreateHttpsClient(factory);

        using var read = await client.GetAsync($"/paper/proposals/{ProposalId:D}");
        using var mutation = await client.PostAsync(
            $"/paper/proposals/{ProposalId:D}/confirm?handler=Approve", content: null);
        using var loginPage = await client.GetAsync("/paper/login");
        var loginHtml = await loginPage.Content.ReadAsStringAsync();
        using var postWithoutToken = await client.PostAsync(
            "/paper/login", new FormUrlEncodedContent(new Dictionary<string, string>
            {
                ["Username"] = Username,
                ["Password"] = Password,
            }));

        Assert.Equal(HttpStatusCode.Unauthorized, read.StatusCode);
        Assert.Equal(HttpStatusCode.Unauthorized, mutation.StatusCode);
        Assert.Equal(HttpStatusCode.OK, loginPage.StatusCode);
        Assert.False(postWithoutToken.IsSuccessStatusCode);
        Assert.DoesNotContain(OperatorToken, loginHtml, StringComparison.Ordinal);
        Assert.Empty(paperBackend.RequestUris);
    }

    [Fact]
    public async Task LoginUsesAntiforgeryAndFixedRedirectAndLogoutIsPostOnly()
    {
        using var paperBackend = StubHttpHandler.Json(HttpStatusCode.OK, PendingProposalJson());
        await using var factory = CreatePaperFactory(paperBackend, enabled: true);
        using var client = CreateHttpsClient(factory);

        using var loginPage = await client.GetAsync("/paper/login");
        var html = await loginPage.Content.ReadAsStringAsync();
        var antiforgeryCookie = string.Join("; ", loginPage.Headers.GetValues("Set-Cookie"));
        Assert.Contains("__Host-ScalpAI.Antiforgery", antiforgeryCookie, StringComparison.Ordinal);
        Assert.Contains("secure", antiforgeryCookie, StringComparison.OrdinalIgnoreCase);
        var token = ExtractAntiforgeryToken(html);
        using var login = await client.PostAsync("/paper/login", new FormUrlEncodedContent(
            new Dictionary<string, string>
            {
                ["__RequestVerificationToken"] = token,
                ["Username"] = Username,
                ["Password"] = Password,
            }));
        var setCookie = string.Join("; ", login.Headers.GetValues("Set-Cookie"));

        Assert.Equal(HttpStatusCode.Redirect, login.StatusCode);
        Assert.Equal("/signals", login.Headers.Location?.OriginalString);
        Assert.Contains("__Host-ScalpAI.PaperOperator", setCookie, StringComparison.Ordinal);
        Assert.Contains("secure", setCookie, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("httponly", setCookie, StringComparison.OrdinalIgnoreCase);
        Assert.Contains("samesite=lax", setCookie, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("expires=", setCookie, StringComparison.OrdinalIgnoreCase);
        Assert.DoesNotContain("ReturnUrl", login.Headers.Location?.OriginalString ?? string.Empty, StringComparison.OrdinalIgnoreCase);

        using var details = await client.GetAsync($"/paper/proposals/{ProposalId:D}");
        Assert.Equal(HttpStatusCode.OK, details.StatusCode);
        var detailsHtml = await details.Content.ReadAsStringAsync();
        var authenticatedToken = ExtractAntiforgeryToken(detailsHtml);

        using var logoutGet = await client.GetAsync("/paper/logout");
        Assert.Equal(HttpStatusCode.MethodNotAllowed, logoutGet.StatusCode);
        using var logout = await client.PostAsync(
            "/paper/logout", new FormUrlEncodedContent(
                new Dictionary<string, string> { ["__RequestVerificationToken"] = authenticatedToken }));
        Assert.Equal(HttpStatusCode.Redirect, logout.StatusCode);
        Assert.Equal("/signals", logout.Headers.Location?.OriginalString);
        Assert.Single(paperBackend.RequestUris);
    }

    [Theory]
    [InlineData("10.0.0.5", "10.0.0.5", HttpStatusCode.OK)]
    [InlineData("10.0.0.0/24", "10.0.0.5", HttpStatusCode.OK)]
    [InlineData("10.0.0.5", "10.0.0.9", HttpStatusCode.BadRequest)]
    [InlineData("", "10.0.0.5", HttpStatusCode.BadRequest)]
    public async Task ForwardedProtoIsHonouredOnlyFromConfiguredProxies(
        string trustedProxies, string peerAddress, HttpStatusCode expected)
    {
        using var paperBackend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreatePaperFactory(paperBackend, enabled: true, trustedProxies, peerAddress);
        using var client = factory.CreateClient(new WebApplicationFactoryClientOptions
        {
            BaseAddress = new Uri("http://localhost"),
            AllowAutoRedirect = false,
        });
        using var request = new HttpRequestMessage(HttpMethod.Get, "/paper/login");
        request.Headers.Add("X-Forwarded-Proto", "https");

        using var response = await client.SendAsync(request);

        Assert.Equal(expected, response.StatusCode);
        if (expected == HttpStatusCode.OK)
        {
            var cookies = string.Join("; ", response.Headers.GetValues("Set-Cookie"));
            Assert.Contains("__Host-ScalpAI.Antiforgery", cookies, StringComparison.Ordinal);
            Assert.Contains("secure", cookies, StringComparison.OrdinalIgnoreCase);
        }

        Assert.Empty(paperBackend.RequestUris);
    }

    [Theory]
    [InlineData("0.0.0.0/0")]
    [InlineData("::/0")]
    [InlineData("0.0.0.0")]
    [InlineData("10")]
    [InlineData("10.0.0.5,proxy.example")]
    [InlineData("10.0.0.5,")]
    public async Task RejectsInvalidTrustedProxiesAtStartup(string trustedProxies)
    {
        using var paperBackend = StubHttpHandler.Json(HttpStatusCode.NotFound, "{}");
        await using var factory = CreatePaperFactory(paperBackend, enabled: true, trustedProxies, "10.0.0.5");

        var exception = Assert.ThrowsAny<Exception>(() => factory.CreateClient());

        Assert.IsAssignableFrom<OptionsValidationException>(exception.GetBaseException());
    }

    private static string ExtractAntiforgeryToken(string html)
    {
        var match = Regex.Match(
            html,
            """<input[^>]*name="__RequestVerificationToken"[^>]*value="([^"]+)"[^>]*>""",
            RegexOptions.CultureInvariant);
        Assert.True(match.Success, "The login form should render an antiforgery token.");
        return WebUtility.HtmlDecode(match.Groups[1].Value);
    }

    private static string PendingProposalJson() => $$"""
        {
          "proposal_id":"{{ProposalId:D}}","status":"pending",
          "instrument_id":"00000000-0000-4000-8000-000000000001",
          "source":"bitvavo","quote_asset":"EUR","reference_entry_price":"10.1",
          "estimated_entry_fill":"10.2","estimated_stop_fill":"9.1","estimated_target_fill":"12.2",
          "quantity":"2.00","stop_loss":"9.5","take_profit":"12.5",
          "created_at":"2026-01-05T10:00:00Z","updated_at":"2026-01-05T10:00:00Z",
          "quote_observed_at":"2026-01-05T09:59:59Z","reasons":[]
        }
        """;

    private static HttpClient CreateHttpsClient(WebApplicationFactory<Program> factory) =>
        factory.CreateClient(new WebApplicationFactoryClientOptions
        {
            BaseAddress = new Uri("https://localhost"),
            AllowAutoRedirect = false,
            HandleCookies = true,
        });

    private static WebApplicationFactory<Program> CreatePaperFactory(
        HttpMessageHandler paperBackend, bool enabled, string? trustedProxies = null, string? peerAddress = null)
    {
        var passwordHash = new PasswordHasher<string>().HashPassword(Username, Password);
        return new WebApplicationFactory<Program>().WithWebHostBuilder(builder =>
        {
            builder.UseEnvironment("Development");
            builder.UseSetting("Backend:BaseUrl", "https://backend.test/");
            builder.UseSetting("PaperTrading:Enabled", enabled.ToString());
            builder.UseSetting("PaperTrading:OperatorUsername", Username);
            builder.UseSetting("PaperTrading:OperatorPasswordHash", passwordHash);
            builder.UseSetting("PaperTrading:BackendOperatorToken", OperatorToken);
            if (trustedProxies is not null)
            {
                builder.UseSetting("ReverseProxy:TrustedProxies", trustedProxies);
            }

            builder.ConfigureTestServices(services =>
            {
                services
                    .AddHttpClient<PaperTradingApiClient>()
                    .ConfigurePrimaryHttpMessageHandler(() => new NonDisposingHandler(paperBackend));
                if (peerAddress is not null)
                {
                    services.AddSingleton<IStartupFilter>(new PeerAddressStartupFilter(IPAddress.Parse(peerAddress)));
                }
            });
        });
    }

    // The test server has no socket peer; this simulates the address of the connecting proxy.
    private sealed class PeerAddressStartupFilter(IPAddress address) : IStartupFilter
    {
        public Action<IApplicationBuilder> Configure(Action<IApplicationBuilder> next) => app =>
        {
            app.Use((context, nextMiddleware) =>
            {
                context.Connection.RemoteIpAddress = address;
                return nextMiddleware();
            });
            next(app);
        };
    }

    private sealed class NonDisposingHandler(HttpMessageHandler inner) : DelegatingHandler(inner)
    {
        protected override void Dispose(bool disposing)
        {
        }
    }
}
