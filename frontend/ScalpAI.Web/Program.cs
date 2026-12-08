using Microsoft.AspNetCore.Diagnostics.HealthChecks;
using Microsoft.AspNetCore.HttpOverrides;
using Microsoft.AspNetCore.Antiforgery;
using Microsoft.AspNetCore.Authentication.Cookies;
using Microsoft.AspNetCore.Identity;
using Microsoft.AspNetCore.Mvc;
using System.Threading.RateLimiting;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Components;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Health;
using ScalpAI.Web.Realtime;
using ScalpAI.Web.Services;

var builder = WebApplication.CreateBuilder(args);
var runtimeAdminSection = builder.Configuration.GetSection(RuntimeAdminOptions.SectionName);
var runtimeAdminEnabled = runtimeAdminSection.GetValue<bool>(nameof(RuntimeAdminOptions.Enabled));
var liveTradingSection = builder.Configuration.GetSection(LiveTradingOptions.SectionName);
var liveTradingEnabled = liveTradingSection.GetValue<bool>(nameof(LiveTradingOptions.Enabled));

builder.Services.AddRazorComponents()
    .AddInteractiveServerComponents();
builder.Services.AddRazorPages(options =>
{
    options.Conventions.AuthorizeFolder("/Paper", "PaperOperator");
    options.Conventions.AuthorizeFolder("/Admin", "PaperOperator");
    options.Conventions.AuthorizeFolder("/Live", "PaperOperator");
    if (!runtimeAdminEnabled)
    {
        options.Conventions.AddFolderRouteModelConvention("/Admin", model => model.Selectors.Clear());
    }

    if (!liveTradingEnabled)
    {
        options.Conventions.AddFolderRouteModelConvention("/Live", model => model.Selectors.Clear());
    }

    options.Conventions.AllowAnonymousToPage("/Paper/Login");
    options.Conventions.ConfigureFilter(new AutoValidateAntiforgeryTokenAttribute());
});

builder.Services.AddOptions<BackendOptions>()
    .Bind(builder.Configuration.GetSection(BackendOptions.SectionName))
    .ValidateDataAnnotations()
    .Validate(BackendOptions.HasHttpBaseUrl, "Backend:BaseUrl must be an absolute HTTP or HTTPS URL.")
    .ValidateOnStart();
builder.Services.AddOptions<RealtimeOptions>()
    .Bind(builder.Configuration.GetSection(RealtimeOptions.SectionName));
builder.Services.AddOptions<BackendEventsOptions>()
    .Bind(builder.Configuration.GetSection(BackendEventsOptions.SectionName))
    .ValidateDataAnnotations()
    // A fixed message: the configured token value must never appear in validation errors.
    .Validate(BackendEventsOptions.HasValidToken,
        "BackendEvents:Token must be a generated 43-256 character URL-safe token when BackendEvents:Enabled is true.")
    .ValidateOnStart();
builder.Services.AddOptions<PaperTradingOptions>()
    .Bind(builder.Configuration.GetSection(PaperTradingOptions.SectionName))
    .Validate(options =>
            PaperTradingOptions.HasValidConfiguration(options) &&
            PaperTradingOptions.HasSafeBackendBaseUrl(
                options, builder.Configuration.GetSection(BackendOptions.SectionName).Get<BackendOptions>()?.BaseUrl),
        "PaperTrading requires an operator username, password hash, URL-safe backend token and safe HTTP(S) backend URL when enabled.")
    .ValidateOnStart();

builder.Services.AddOptions<RuntimeAdminOptions>()
    .Bind(runtimeAdminSection)
    .Validate(options => RuntimeAdminOptions.HasValidConfiguration(
            options,
            builder.Configuration.GetValue<bool>("PaperTrading:Enabled"),
            builder.Configuration["PaperTrading:BackendOperatorToken"],
            builder.Configuration["BackendEvents:Token"]),
        "RuntimeAdmin requires enabled PaperTrading and a separate 43-256 character URL-safe backend token.")
    .Validate(options => RuntimeAdminOptions.HasSecureBackendTransport(
            options, builder.Configuration.GetSection(BackendOptions.SectionName).Get<BackendOptions>()?.BaseUrl),
        "RuntimeAdmin requires an HTTPS Backend:BaseUrl; plain HTTP is only allowed to a loopback host or to RuntimeAdmin:TrustedHttpBackendHost, a single-label internal host name.")
    .ValidateOnStart();

builder.Services.AddOptions<LiveTradingOptions>()
    .Bind(liveTradingSection)
    // Fixed messages: the configured token value must never appear in validation errors.
    .Validate(options => LiveTradingOptions.HasValidConfiguration(
            options,
            builder.Configuration.GetValue<bool>("PaperTrading:Enabled"),
            builder.Configuration["PaperTrading:BackendOperatorToken"],
            builder.Configuration["RuntimeAdmin:BackendToken"],
            builder.Configuration["BackendEvents:Token"]),
        "LiveTrading requires enabled PaperTrading and a separate 43-256 character URL-safe backend token.")
    .Validate(options => LiveTradingOptions.HasSecureBackendTransport(
            options, builder.Configuration.GetSection(BackendOptions.SectionName).Get<BackendOptions>()?.BaseUrl),
        "LiveTrading requires an HTTPS Backend:BaseUrl; plain HTTP is only allowed to a loopback host or to LiveTrading:TrustedHttpBackendHost, a single-label internal host name.")
    .ValidateOnStart();

builder.Services.AddOptions<ReverseProxyOptions>()
    .Bind(builder.Configuration.GetSection(ReverseProxyOptions.SectionName))
    .Validate(ReverseProxyOptions.HasValidTrustedProxies,
        "ReverseProxy:TrustedProxies must be a comma-separated list of explicit IP addresses or CIDR networks.")
    .ValidateOnStart();
ReverseProxyOptions.TryParseTrustedProxies(
    builder.Configuration.GetSection(ReverseProxyOptions.SectionName)[nameof(ReverseProxyOptions.TrustedProxies)],
    out var trustedProxies,
    out var trustedNetworks);
var forwardedHeadersEnabled = trustedProxies.Count > 0 || trustedNetworks.Count > 0;
builder.Services.Configure<ForwardedHeadersOptions>(options =>
{
    // Only the scheme is taken from the proxy; the connection address stays the identity
    // used for login rate limiting.
    options.ForwardedHeaders = ForwardedHeaders.XForwardedProto;
    options.ForwardLimit = 1;
    options.KnownProxies.Clear();
    options.KnownIPNetworks.Clear();
    foreach (var proxy in trustedProxies)
    {
        options.KnownProxies.Add(proxy);
    }

    foreach (var network in trustedNetworks)
    {
        options.KnownIPNetworks.Add(network);
    }
});

builder.Services.AddSingleton(TimeProvider.System);
builder.Services.AddHttpClient<BackendApiClient>((services, client) =>
{
    var options = services.GetRequiredService<IOptions<BackendOptions>>().Value;
    var baseUrl = options.BaseUrl!.ToString();
    // Relative API paths resolve under the configured base path only when it ends with a slash.
    client.BaseAddress = new Uri(baseUrl.EndsWith('/') ? baseUrl : baseUrl + "/");
    client.Timeout = TimeSpan.FromSeconds(options.TimeoutSeconds);
});
builder.Services.AddScoped<DashboardService>();

builder.Services.AddAuthentication(CookieAuthenticationDefaults.AuthenticationScheme)
    .AddCookie(options =>
    {
        options.Cookie.Name = "__Host-ScalpAI.PaperOperator";
        options.Cookie.Path = "/";
        options.Cookie.HttpOnly = true;
        options.Cookie.SecurePolicy = CookieSecurePolicy.Always;
        options.Cookie.SameSite = SameSiteMode.Lax;
        options.ExpireTimeSpan = TimeSpan.FromMinutes(30);
        options.SlidingExpiration = false;
        options.LoginPath = "/paper/login";
        options.Events = new CookieAuthenticationEvents
        {
            OnRedirectToLogin = context =>
            {
                context.Response.StatusCode = StatusCodes.Status401Unauthorized;
                return Task.CompletedTask;
            },
            OnRedirectToAccessDenied = context =>
            {
                context.Response.StatusCode = StatusCodes.Status403Forbidden;
                return Task.CompletedTask;
            },
        };
    });
builder.Services.AddAuthorization(options =>
    options.AddPolicy("PaperOperator", policy =>
        policy.RequireAuthenticatedUser().RequireClaim("paper_operator", "true")));
builder.Services.AddSingleton<IPasswordHasher<string>, PasswordHasher<string>>();
builder.Services.AddAntiforgery(options =>
{
    options.Cookie.Name = "__Host-ScalpAI.Antiforgery";
    options.Cookie.Path = "/";
    options.Cookie.HttpOnly = true;
    // Blazor may be served over HTTP; the HTTPS-only operator forms receive a Secure cookie.
    options.Cookie.SecurePolicy = CookieSecurePolicy.SameAsRequest;
    options.Cookie.SameSite = SameSiteMode.Lax;
});
builder.Services.AddRateLimiter(options =>
{
    options.RejectionStatusCode = StatusCodes.Status429TooManyRequests;
    options.AddPolicy("PaperLogin", context =>
        RateLimitPartition.GetFixedWindowLimiter(
            context.Connection.RemoteIpAddress?.ToString() ?? "unknown",
            _ => new FixedWindowRateLimiterOptions
            {
                PermitLimit = 5,
                Window = TimeSpan.FromMinutes(1),
                QueueLimit = 0,
                AutoReplenishment = true,
            }));
});

if (builder.Configuration.GetValue<bool>("PaperTrading:Enabled"))
{
    builder.Services.AddHttpClient<PaperTradingApiClient>((services, client) =>
    {
        var backend = services.GetRequiredService<IOptions<BackendOptions>>().Value;
        var baseUrl = backend.BaseUrl!.ToString();
        client.BaseAddress = new Uri(baseUrl.EndsWith('/') ? baseUrl : baseUrl + "/");
        client.Timeout = TimeSpan.FromSeconds(backend.TimeoutSeconds);
    }).ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler { AllowAutoRedirect = false });
}

if (runtimeAdminEnabled)
{
    builder.Services.AddHttpClient<RuntimeAdminApiClient>((services, client) =>
    {
        var backend = services.GetRequiredService<IOptions<BackendOptions>>().Value;
        var baseUrl = backend.BaseUrl!.ToString();
        client.BaseAddress = new Uri(baseUrl.EndsWith('/') ? baseUrl : baseUrl + "/");
        client.Timeout = TimeSpan.FromSeconds(backend.TimeoutSeconds);
    })
        .ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler
        {
            AllowAutoRedirect = false,
            UseCookies = false,
        })
        .RemoveAllLoggers();

    // TASK-024B job routes use the same admin token and trusted backend transport as runtime admin.
    builder.Services.AddHttpClient<BacktestAdminApiClient>((services, client) =>
    {
        var backend = services.GetRequiredService<IOptions<BackendOptions>>().Value;
        var baseUrl = backend.BaseUrl!.ToString();
        client.BaseAddress = new Uri(baseUrl.EndsWith('/') ? baseUrl : baseUrl + "/");
        client.Timeout = TimeSpan.FromSeconds(backend.TimeoutSeconds);
    })
        .ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler
        {
            AllowAutoRedirect = false,
            UseCookies = false,
        })
        .RemoveAllLoggers();
}

if (liveTradingEnabled)
{
    builder.Services.AddHttpClient<LiveTradingApiClient>((services, client) =>
    {
        var backend = services.GetRequiredService<IOptions<BackendOptions>>().Value;
        var baseUrl = backend.BaseUrl!.ToString();
        client.BaseAddress = new Uri(baseUrl.EndsWith('/') ? baseUrl : baseUrl + "/");
        client.Timeout = TimeSpan.FromSeconds(backend.TimeoutSeconds);
    })
        .ConfigurePrimaryHttpMessageHandler(() => new SocketsHttpHandler
        {
            AllowAutoRedirect = false,
            UseCookies = false,
        })
        .RemoveAllLoggers();
}

builder.Services.AddSignalR();
builder.Services.AddSingleton<RealtimeUpdateService>();
builder.Services.AddSingleton<IRealtimeUpdatePublisher>(services => services.GetRequiredService<RealtimeUpdateService>());
builder.Services.AddSingleton<IRealtimeUpdateSubscriber>(services => services.GetRequiredService<RealtimeUpdateService>());

// One backend event stream consumer per frontend process, never one per browser.
builder.Services.AddSingleton<BackendEventStreamStatus>();
builder.Services.AddSingleton<IBackendEventStreamStatus>(services => services.GetRequiredService<BackendEventStreamStatus>());
builder.Services.AddSingleton<IBackendEventConnectionFactory, ClientWebSocketConnectionFactory>();
builder.Services.AddHostedService<BackendEventStreamService>();

builder.Services.AddHealthChecks().AddCheck<BackendReadinessHealthCheck>("backend");

var app = builder.Build();

if (forwardedHeadersEnabled)
{
    // Must run before HSTS, HTTPS redirection and the /paper HTTPS gate.
    app.Use(async (context, next) =>
    {
        // Without a peer address the proxy allow-list cannot be checked, so the header is not trusted.
        if (context.Connection.RemoteIpAddress is null)
        {
            context.Request.Headers.Remove("X-Forwarded-Proto");
        }

        await next();
    });
    app.UseForwardedHeaders();
}

app.Use(async (context, next) =>
{
    var path = context.Request.Path;
    var isAdmin = path.StartsWithSegments("/admin", StringComparison.OrdinalIgnoreCase);
    var isLive = path.StartsWithSegments("/live", StringComparison.OrdinalIgnoreCase);
    if (isAdmin || isLive || path.StartsWithSegments("/paper", StringComparison.OrdinalIgnoreCase))
    {
        context.Response.Headers["Cache-Control"] = "no-store";
    }

    if (isAdmin && (!runtimeAdminEnabled || !context.Request.IsHttps))
    {
        context.Response.StatusCode = runtimeAdminEnabled
            ? StatusCodes.Status400BadRequest
            : StatusCodes.Status404NotFound;
        return;
    }

    if (isLive && (!liveTradingEnabled || !context.Request.IsHttps))
    {
        context.Response.StatusCode = liveTradingEnabled
            ? StatusCodes.Status400BadRequest
            : StatusCodes.Status404NotFound;
        return;
    }

    await next();
});

if (!app.Environment.IsDevelopment())
{
    app.UseExceptionHandler("/Error", createScopeForErrors: true);
    // The default HSTS value is 30 days. You may want to change this for production scenarios, see https://aka.ms/aspnetcore-hsts.
    app.UseHsts();
}
app.UseWhen(
    context => !context.Request.Path.StartsWithSegments("/paper", StringComparison.OrdinalIgnoreCase) &&
        !context.Request.Path.StartsWithSegments("/admin", StringComparison.OrdinalIgnoreCase) &&
        !context.Request.Path.StartsWithSegments("/live", StringComparison.OrdinalIgnoreCase),
    branch => branch.UseStatusCodePagesWithReExecute("/not-found", createScopeForStatusCodePages: true));
app.UseHttpsRedirection();
app.Use(async (context, next) =>
{
    if (app.Configuration.GetValue<bool>("PaperTrading:Enabled") &&
        context.Request.Path.StartsWithSegments("/paper", StringComparison.OrdinalIgnoreCase) &&
        !context.Request.IsHttps)
    {
        context.Response.StatusCode = StatusCodes.Status400BadRequest;
        return;
    }

    await next();
});

app.UseRouting();
app.UseRateLimiter();
app.UseAuthentication();
app.UseAuthorization();
app.UseAntiforgery();

app.MapHealthChecks("/health/live", new HealthCheckOptions { Predicate = _ => false });
app.MapHealthChecks("/health/ready");
app.MapRealtimeEndpoints();
if (app.Configuration.GetValue<bool>("PaperTrading:Enabled"))
{
    app.MapRazorPages();
}
app.MapStaticAssets();
app.MapRazorComponents<App>()
    .AddInteractiveServerRenderMode();

app.Run();

public partial class Program;
