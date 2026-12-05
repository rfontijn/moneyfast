using Microsoft.AspNetCore.Diagnostics.HealthChecks;
using Microsoft.Extensions.Options;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Components;
using ScalpAI.Web.Configuration;
using ScalpAI.Web.Health;
using ScalpAI.Web.Realtime;
using ScalpAI.Web.Services;

var builder = WebApplication.CreateBuilder(args);

builder.Services.AddRazorComponents()
    .AddInteractiveServerComponents();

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

if (!app.Environment.IsDevelopment())
{
    app.UseExceptionHandler("/Error", createScopeForErrors: true);
    // The default HSTS value is 30 days. You may want to change this for production scenarios, see https://aka.ms/aspnetcore-hsts.
    app.UseHsts();
}
app.UseStatusCodePagesWithReExecute("/not-found", createScopeForStatusCodePages: true);
app.UseHttpsRedirection();

app.UseAntiforgery();

app.MapHealthChecks("/health/live", new HealthCheckOptions { Predicate = _ => false });
app.MapHealthChecks("/health/ready");
app.MapRealtimeEndpoints();
app.MapStaticAssets();
app.MapRazorComponents<App>()
    .AddInteractiveServerRenderMode();

app.Run();

public partial class Program;
