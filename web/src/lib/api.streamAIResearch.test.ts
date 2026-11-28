import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import api, {
  type AIResearchResponse,
  type AIResearchStep,
} from "./api";

function makeStreamResponse(
  chunks: string[],
  init: ResponseInit = {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  },
): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk));
      }
      controller.close();
    },
  });
  return new Response(body, init);
}

describe("api.streamAIResearch", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    document.cookie = "elder_csrf_token=csrf-test-token-123; path=/";
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    document.cookie =
      "elder_csrf_token=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
    vi.restoreAllMocks();
  });

  it("streams status, step, token, ignores ping, handles split chunks and CRLF, and resolves on done", async () => {
    const stepPayload: AIResearchStep = {
      step: 1,
      tool: "universal_search",
      endpoint: "/api/v1/search",
      arguments: { q: "db" },
      status: "ok",
      result_preview: '{"items":[]}',
    };
    const donePayload: AIResearchResponse = {
      answer: "Hello world",
      model: "gemma4:e4b",
      steps: [stepPayload],
      citations: [
        {
          resource_type: "entity",
          id: 9,
          name: "db-primary",
          url: "/entities/9",
        },
      ],
      tool_count: 87,
      enabled_modules: ["infrastructure"],
    };

    const fetchMock = vi.fn().mockResolvedValue(
      makeStreamResponse([
        'event: ping\ndata: {"ts":1700000000}\n\n',
        'event: status\r\ndata: {"message":"Searching',
        ' Elder...","step":1}\r\n\r\n',
        `event: step\ndata: ${JSON.stringify(stepPayload)}\n\n`,
        'event: token\ndata: {"delta":"Hello "}\n\nevent: token\ndata: {"delta":"world"}\n\n',
        `event: done\ndata: ${JSON.stringify(donePayload)}\n\n`,
      ]),
    );
    globalThis.fetch = fetchMock;

    const onStatus = vi.fn();
    const onStep = vi.fn();
    const onToken = vi.fn();
    const onDone = vi.fn();
    const onError = vi.fn();

    const result = await api.streamAIResearch(
      { query: "Find db", model: "gemma4:e4b", history: [] },
      { onStatus, onStep, onToken, onDone, onError },
    );

    expect(fetchMock).toHaveBeenCalledWith(
      "/api/v1/search/ai-research/stream",
      expect.objectContaining({
        method: "POST",
        credentials: "include",
        headers: expect.objectContaining({
          "Content-Type": "application/json",
          Accept: "text/event-stream",
          "X-CSRF-Token": "csrf-test-token-123",
        }),
        body: JSON.stringify({
          query: "Find db",
          model: "gemma4:e4b",
          history: [],
        }),
      }),
    );

    expect(onStatus).toHaveBeenCalledTimes(1);
    expect(onStatus).toHaveBeenCalledWith({
      message: "Searching Elder...",
      step: 1,
    });
    expect(onStep).toHaveBeenCalledTimes(1);
    expect(onStep).toHaveBeenCalledWith(stepPayload);
    expect(onToken).toHaveBeenNthCalledWith(1, "Hello ");
    expect(onToken).toHaveBeenNthCalledWith(2, "world");
    expect(onDone).toHaveBeenCalledWith(donePayload);
    expect(onError).not.toHaveBeenCalled();
    expect(result).toEqual(donePayload);
  });

  it("rejects with server message and calls onError on SSE error event", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      makeStreamResponse([
        'event: status\ndata: {"message":"Connecting..."}\n\n',
        'event: error\ndata: {"error":"OLLAMA_TIMEOUT","message":"Ollama timed out after 120s"}\n\n',
      ]),
    );
    globalThis.fetch = fetchMock;

    const onError = vi.fn();

    await expect(
      api.streamAIResearch({ query: "Timeout test" }, { onError }),
    ).rejects.toMatchObject({
      message: "Ollama timed out after 120s",
      response: {
        data: {
          error: "OLLAMA_TIMEOUT",
          message: "Ollama timed out after 120s",
        },
      },
    });

    expect(onError).toHaveBeenCalledWith({
      error: "OLLAMA_TIMEOUT",
      message: "Ollama timed out after 120s",
    });
  });

  it("rejects with parsed JSON error body on non-OK HTTP responses", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({
          error: "OLLAMA_UNAVAILABLE",
          message: "Unable to reach Ollama",
        }),
        {
          status: 503,
          headers: { "Content-Type": "application/json" },
        },
      ),
    );
    globalThis.fetch = fetchMock;

    await expect(
      api.streamAIResearch({ query: "Down test" }),
    ).rejects.toMatchObject({
      message: "Unable to reach Ollama",
      response: {
        status: 503,
        data: {
          error: "OLLAMA_UNAVAILABLE",
          message: "Unable to reach Ollama",
        },
      },
    });
  });

  it("rejects when the stream ends without a done event", async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      makeStreamResponse([
        'event: status\ndata: {"message":"Starting..."}\n\n',
      ]),
    );
    globalThis.fetch = fetchMock;

    await expect(
      api.streamAIResearch({ query: "Truncated stream" }),
    ).rejects.toThrow(/ended unexpectedly/i);
  });

  it("forwards AbortSignal to fetch", async () => {
    const controller = new AbortController();
    const fetchMock = vi.fn().mockImplementation((_url, init?: RequestInit) => {
      expect(init?.signal).toBe(controller.signal);
      return Promise.reject(new DOMException("Aborted", "AbortError"));
    });
    globalThis.fetch = fetchMock;

    controller.abort();
    await expect(
      api.streamAIResearch(
        { query: "Cancel test" },
        { signal: controller.signal },
      ),
    ).rejects.toMatchObject({ name: "AbortError" });
  });
});
