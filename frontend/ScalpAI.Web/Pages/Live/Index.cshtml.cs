using Microsoft.AspNetCore.Authorization;
using Microsoft.AspNetCore.Mvc;
using Microsoft.AspNetCore.Mvc.RazorPages;
using ScalpAI.Web.ApiClients;
using ScalpAI.Web.Models;

namespace ScalpAI.Web.Pages.Live;

[Authorize(Policy = "PaperOperator")]
public sealed class IndexModel(LiveTradingApiClient liveApi) : PageModel
{
    public LiveStateResponse? State { get; private set; }
    public IReadOnlyList<LiveProposalResponse>? Proposals { get; private set; }
    public IReadOnlyList<LivePositionResponse>? Positions { get; private set; }
    public IReadOnlyList<LiveIncidentResponse>? Incidents { get; private set; }

    public string? StateMessage { get; private set; }
    public string? ProposalsMessage { get; private set; }
    public string? PositionsMessage { get; private set; }
    public string? IncidentsMessage { get; private set; }
    public string? ActionMessage { get; private set; }

    public async Task<IActionResult> OnGetAsync()
    {
        await LoadAsync();
        return Page();
    }

    /// <summary>Emergency stop. Never cancels, sells or removes the protective stop.</summary>
    public async Task<IActionResult> OnPostDisableAsync()
    {
        var result = await liveApi.DisableAsync(HttpContext.RequestAborted);
        ActionMessage = result.IsSuccess
            ? "Emergency stop applied: no new live entries. Open positions and their stops are unchanged."
            : "Emergency stop: " + LivePageSupport.Describe(result.Error!);
        await LoadAsync();
        return Page();
    }

    public async Task<IActionResult> OnPostArmAsync([FromForm(Name = "confirm_arm")] bool confirmArm)
    {
        if (!confirmArm)
        {
            ActionMessage = "Confirm that you want to allow new live entries before arming. Nothing was changed.";
        }
        else
        {
            var result = await liveApi.ArmAsync(HttpContext.RequestAborted);
            ActionMessage = result.IsSuccess
                ? "Live trading is armed. Every entry still needs its own explicit approval."
                : "Arm: " + LivePageSupport.Describe(result.Error!);
        }

        await LoadAsync();
        return Page();
    }

    public async Task<IActionResult> OnPostResolveAsync(
        [FromForm(Name = "incident_id")] Guid incidentId,
        [FromForm(Name = "reason")] string? reason)
    {
        var normalized = LiveReasonRequest.Normalize(reason);
        if (incidentId == Guid.Empty || normalized is null)
        {
            ActionMessage = "Enter a reason of 1-256 characters to resolve the incident. Nothing was changed.";
        }
        else
        {
            var result = await liveApi.ResolveIncidentAsync(incidentId, normalized, HttpContext.RequestAborted);
            ActionMessage = result.IsSuccess
                ? "The incident was resolved. It stays recorded with your reason."
                : "Resolve incident: " + LivePageSupport.Describe(result.Error!);
        }

        await LoadAsync();
        return Page();
    }

    public async Task<IActionResult> OnPostReleaseAsync(
        [FromForm(Name = "order_id")] Guid orderId,
        [FromForm(Name = "reason")] string? reason,
        [FromForm(Name = "confirm_checked")] bool confirmChecked)
    {
        var normalized = LiveReasonRequest.Normalize(reason);
        if (orderId == Guid.Empty || normalized is null || !confirmChecked)
        {
            ActionMessage = "Confirm that you checked the Bitvavo order history and balance, and enter a reason " +
                            "of 1-256 characters. Nothing was changed.";
        }
        else
        {
            var result = await liveApi.ReleaseUnknownOrderAsync(orderId, normalized, HttpContext.RequestAborted);
            ActionMessage = result.IsSuccess
                ? "The unknown order was released. Its incident stays recorded."
                : "Release order: " + LivePageSupport.Describe(result.Error!);
        }

        await LoadAsync();
        return Page();
    }

    private async Task LoadAsync()
    {
        var cancellationToken = HttpContext.RequestAborted;
        var state = liveApi.GetStateAsync(cancellationToken);
        var proposals = liveApi.ListProposalsAsync(pendingOnly: true, cancellationToken);
        var positions = liveApi.ListPositionsAsync(openOnly: true, cancellationToken);
        var incidents = liveApi.ListIncidentsAsync(openOnly: true, cancellationToken);

        var stateResult = await state;
        State = stateResult.Value;
        StateMessage = stateResult.Error is { } stateError ? LivePageSupport.Describe(stateError) : null;

        var proposalsResult = await proposals;
        Proposals = proposalsResult.Value;
        ProposalsMessage = proposalsResult.Error is { } proposalsError ? LivePageSupport.Describe(proposalsError) : null;

        var positionsResult = await positions;
        Positions = positionsResult.Value;
        PositionsMessage = positionsResult.Error is { } positionsError ? LivePageSupport.Describe(positionsError) : null;

        var incidentsResult = await incidents;
        Incidents = incidentsResult.Value;
        IncidentsMessage = incidentsResult.Error is { } incidentsError ? LivePageSupport.Describe(incidentsError) : null;
    }
}
