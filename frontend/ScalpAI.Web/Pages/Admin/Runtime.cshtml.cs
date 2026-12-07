using System.Security.Claims;
using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Admin;

[Authorize(Policy = "PaperOperator")]
public sealed class RuntimeModel(RuntimeAdminApiClient adminApi) : PageModel
{
    public RuntimeStatusResponse? Status { get; private set; }
    public string? ActionMessage { get; private set; }
    public string? LoadMessage { get; private set; }
    public RuntimeConflictState? ConflictState { get; private set; }
    public bool CanChange => Status?.DesiredStateAvailable == true && !RequiresManualRefresh;
    private bool RequiresManualRefresh { get; set; }

    public async Task<IActionResult> OnGetAsync()
    {
        await LoadAsync();
        return Page();
    }

    public async Task<IActionResult> OnPostAsync(
        [FromForm(Name = "component_id")] string? componentId,
        [FromForm(Name = "enabled")] bool? enabled,
        [FromForm(Name = "expected_version")] long? expectedVersion)
    {
        if (!ModelState.IsValid || !RuntimeComponentIds.IsKnown(componentId) ||
            enabled is null || expectedVersion is null or < 0)
        {
            ActionMessage = "The requested change is invalid. Refresh the page and try again.";
            return Page();
        }

        var actor = User.FindFirstValue(ClaimTypes.Name);
        if (!RuntimeComponentUpdateRequest.IsValidActor(actor))
        {
            ActionMessage = "The signed-in operator name is not valid for runtime changes.";
            return Page();
        }

        var result = await adminApi.SetComponentAsync(
            componentId!, enabled.Value, expectedVersion.Value, actor!, HttpContext.RequestAborted);
        if (result.Value is { } state)
        {
            ActionMessage = state.Actual == "failed"
                ? $"{DisplayName(state.Id)} failed to apply the change (error: {state.ErrorCode ?? "not reported"})."
                : $"{DisplayName(state.Id)}: desired {OnOff(state.Desired)}; actual {state.Actual}.";
        }
        else if (result.Error is { } error)
        {
            RequiresManualRefresh = error.IsUncertain;
            ConflictState = error.Current;
            ActionMessage = Describe(error);
        }

        await LoadAsync();
        return Page();
    }

    private async Task LoadAsync()
    {
        var result = await adminApi.GetStatusAsync(HttpContext.RequestAborted);
        Status = result.Value;
        if (result.Error is { } error)
        {
            LoadMessage = Describe(error);
        }
    }

    private static string Describe(RuntimeAdminError error)
    {
        if (error.IsUncertain)
        {
            return "Outcome unknown. Refresh the page before trying again.";
        }

        return (error.Kind, error.Code) switch
        {
            (RuntimeAdminErrorKind.Conflict, "version_conflict") => "Someone else changed this component.",
            (RuntimeAdminErrorKind.Conflict, "prerequisite_disabled") =>
                $"Required components are disabled: {ComponentList(error.Components, "not reported")}.",
            (RuntimeAdminErrorKind.Conflict, "dependents_enabled") =>
                $"Dependent components are still enabled: {ComponentList(error.Components, "not reported")}.",
            (RuntimeAdminErrorKind.Conflict, "component_not_allowed") =>
                "This component is disabled in configuration.",
            (RuntimeAdminErrorKind.Conflict, _) => "The backend rejected the change because of a conflict.",
            (RuntimeAdminErrorKind.NotFound, _) => "The runtime component or admin endpoint was not found.",
            (RuntimeAdminErrorKind.Unavailable, _) => "The desired runtime state is currently unavailable.",
            (RuntimeAdminErrorKind.Unauthorized, _) => "The backend rejected the runtime admin credential.",
            (RuntimeAdminErrorKind.Unprocessable, _) => "The backend rejected the submitted change.",
            (RuntimeAdminErrorKind.InvalidResponse, _) => "The backend returned an invalid runtime response.",
            (RuntimeAdminErrorKind.Timeout, _) => "The runtime status request timed out.",
            (RuntimeAdminErrorKind.ConnectionFailed, _) => "Could not connect to the runtime admin API.",
            _ => "The runtime admin API returned an unexpected response.",
        };
    }

    public static string OnOff(bool enabled) => enabled ? "On" : "Off";

    public static string ComponentList(IReadOnlyList<string>? ids, string empty = "None") =>
        ids is { Count: > 0 } ? string.Join(", ", ids.Select(DisplayName)) : empty;

    public static string DisplayName(string id) => id switch
    {
        RuntimeComponentIds.MarketDataStream => "Market data stream",
        RuntimeComponentIds.CandleAggregation => "Candle aggregation",
        RuntimeComponentIds.MarketScanner => "Market scanner",
        RuntimeComponentIds.SignalPersistence => "Signal persistence",
        RuntimeComponentIds.PaperTrading => "Paper trading",
        _ => "Unknown component",
    };
}
