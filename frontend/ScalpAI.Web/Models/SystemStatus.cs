namespace ScalpAI.Web.Models;

public enum ComponentState
{
    Unknown,
    Healthy,
    Unavailable,
}

public sealed record ComponentStatus(ComponentState State, string Detail);

public sealed record SystemStatusSnapshot(
    ComponentStatus Backend,
    ComponentStatus Database,
    string Environment,
    DateTimeOffset CheckedAt,
    DateTimeOffset? LastSuccessfulCheckAt)
{
    public bool IsHealthy =>
        Backend.State == ComponentState.Healthy && Database.State == ComponentState.Healthy;
}
