// Copyright (c) 2026 Soulbridge contributors.
// SPDX-License-Identifier: AGPL-3.0-only
// Local integration for slskd 0.26.2. See the upstream LICENSE including Additional Terms.
namespace slskd;

using System;
using System.Net.Http;
using System.Net.Http.Json;
using System.Runtime.CompilerServices;
using System.Threading;
using System.Threading.Tasks;
using Microsoft.AspNetCore.Http;
using Soulseek;

internal static class BridgeDecision
{
    private static readonly HttpClient Http = new(new HttpClientHandler
    {
        AllowAutoRedirect = false,
        UseProxy = false,
    });

    private static readonly string Key = Environment.GetEnvironmentVariable("SOULBRIDGE_KEY");
    private static readonly string Endpoint = Environment.GetEnvironmentVariable("SOULBRIDGE_URL");
    private static readonly bool Required = Environment.GetEnvironmentVariable("SOULBRIDGE_REQUIRED") == "1";
    private static readonly ConditionalWeakTable<RoomMessageReceivedEventArgs, Lazy<Task<string>>> Rooms = new();

    // Room history and push notifications subscribe to the same event independently.
    internal static Task<string> RoomAsync(RoomMessageReceivedEventArgs e) =>
        Rooms.GetValue(e, arg => new Lazy<Task<string>>(() =>
            ApplyAsync(null, "incoming_public_chat_event", arg.RoomName, arg.Username, arg.Message))).Value;

    internal static async Task<string> ApplyAsync(HttpRequest request, string hook, params string[] args)
    {
        var original = args[^1];
        if (string.IsNullOrEmpty(Endpoint) && !Required)
        {
            return original;
        }

        try
        {
            if (string.IsNullOrEmpty(Key) || Key.Length < 16 ||
                !Uri.TryCreate(Endpoint, UriKind.Absolute, out var uri) ||
                (uri.Scheme != "https" && !(uri.IsLoopback && uri.Scheme == "http")))
            {
                throw new InvalidOperationException("Invalid bridge endpoint or key");
            }

            if (request != null && request.Headers["X-Soulbridge-Processed"].ToString() == Key)
            {
                return original;
            }

            using var deadline = new CancellationTokenSource(TimeSpan.FromMilliseconds(100));
            using var response = await PostAsync(new { hook, args }, deadline.Token);
            var decision = await response.Content.ReadFromJsonAsync<Decision>(deadline.Token);
            if (decision == null || (decision.Args != null &&
                (decision.Args.Length != args.Length || decision.Args[^1] == null)))
            {
                throw new InvalidOperationException("Malformed bridge decision");
            }

            deadline.Token.ThrowIfCancellationRequested();
            if (decision.Commit != null)
            {
                _ = CommitAsync(decision.Commit);
            }

            // Neither a filter nor a malformed replacement may redirect chat to another recipient.
            return decision.Args?[^1];
        }
        catch (Exception e)
        {
            Serilog.Log.Warning("Soulbridge unavailable for {Hook} ({Error})", hook, e.GetType().Name);
            return Required ? null : original;
        }
    }

    private static async Task<HttpResponseMessage> PostAsync(object body, CancellationToken deadline)
    {
        using var request = new HttpRequestMessage(HttpMethod.Post, Endpoint);
        request.Headers.Add("X-Soulbridge-Key", Key);
        request.Content = JsonContent.Create(body);
        var response = await Http.SendAsync(request, deadline);
        if (!response.IsSuccessStatusCode)
        {
            response.Dispose();
            throw new HttpRequestException();
        }

        return response;
    }

    private static async Task CommitAsync(string commit)
    {
        try
        {
            using var deadline = new CancellationTokenSource(TimeSpan.FromSeconds(10));
            using var response = await PostAsync(new { commit }, deadline.Token);
        }
        catch (Exception e)
        {
            Serilog.Log.Warning("Soulbridge child actions could not be confirmed ({Error})", e.GetType().Name);
        }
    }

    private sealed record Decision(string[] Args, string Commit);
}
