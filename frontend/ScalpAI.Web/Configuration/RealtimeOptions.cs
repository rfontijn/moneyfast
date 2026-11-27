namespace ScalpAI.Web.Configuration;

public sealed class RealtimeOptions
{
    public const string SectionName = "Realtime";

    /// <summary>
    /// Enables the diagnostic test-event endpoint and dashboard button. Keep disabled outside development.
    /// </summary>
    public bool EnableTestEvents { get; set; }
}
