namespace ScalpAI.Web.Models;

/// <summary>
/// Envelope for realtime updates pushed to UI clients. <see cref="Type"/> is a dotted event name
/// (for example <c>system.test</c>) so future backend event types can be added without breaking clients.
/// </summary>
public sealed record RealtimeUpdate(string Type, string Message, DateTimeOffset OccurredAt, string Source)
{
    public const string TestEventType = "system.test";
}
