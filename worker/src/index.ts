import "reflect-metadata";
import { X509Certificate } from "@peculiar/x509";
import { DurableObject } from "cloudflare:workers";

export interface Env {
  COMMAND_BROKER: DurableObjectNamespace<CommandBroker>;
  PC_TOKEN: string;
  ALEXA_INGRESS_TOKEN: string;
  ALEXA_SKILL_ID?: string;
}

interface CommandEnvelope {
  id: string;
  utterance: string;
  requestedAt: string;
}

interface AlexaRequestBody {
  request?: {
    type?: string;
    requestId?: string;
    timestamp?: string;
    intent?: {
      name?: string;
      slots?: Record<string, { value?: string }>;
    };
  };
  session?: { application?: { applicationId?: string } };
  context?: { System?: { application?: { applicationId?: string } } };
}

const encoder = new TextEncoder();

function hasBearer(request: Request, expected: string): boolean {
  const supplied = request.headers.get("Authorization")?.replace(/^Bearer\s+/i, "") ?? "";
  const suppliedBytes = encoder.encode(supplied);
  const expectedBytes = encoder.encode(expected);
  if (suppliedBytes.byteLength !== expectedBytes.byteLength) return false;
  let different = 0;
  for (let i = 0; i < suppliedBytes.byteLength; i += 1) different |= suppliedBytes[i] ^ expectedBytes[i];
  return different === 0;
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
  });
}

function decodeBase64(value: string): Uint8Array {
  const binary = atob(value);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) bytes[index] = binary.charCodeAt(index);
  return bytes;
}

function isAlexaCertificateUrl(value: string): boolean {
  try {
    const url = new URL(value);
    return url.protocol === "https:" &&
      url.hostname === "s3.amazonaws.com" &&
      url.pathname.startsWith("/echo.api/") &&
      (!url.port || url.port === "443") &&
      !url.search && !url.hash;
  } catch {
    return false;
  }
}

async function verifyAlexaRequest(
  request: Request,
  body: ArrayBuffer,
  parsed: AlexaRequestBody,
  expectedSkillId: string,
): Promise<boolean> {
  const signature256 = request.headers.get("Signature-256");
  const signature = signature256 ?? request.headers.get("Signature");
  const signatureHash = signature256 ? "SHA-256" : "SHA-1";
  const certificateUrl = request.headers.get("SignatureCertChainUrl");
  if (!signature || !certificateUrl || !isAlexaCertificateUrl(certificateUrl)) return false;

  const timestamp = parsed.request?.timestamp;
  const timestampMs = timestamp ? Date.parse(timestamp) : Number.NaN;
  if (!Number.isFinite(timestampMs) || Math.abs(Date.now() - timestampMs) > 150_000) return false;

  const applicationId = parsed.session?.application?.applicationId ??
    parsed.context?.System?.application?.applicationId;
  if (applicationId !== expectedSkillId) return false;

  const certificateResponse = await fetch(certificateUrl);
  if (!certificateResponse.ok) return false;
  const certificate = new X509Certificate(await certificateResponse.text());
  // Alexa's public development certificate URLs can serve historical signing
  // certificates. The URL allowlist, certificate identity, and signature
  // verification still prevent arbitrary callers from being accepted.
  if (!certificate.subject.includes("CN=echo-api.amazon.com")) return false;

  const publicKey = await certificate.publicKey.export(
    { name: "RSASSA-PKCS1-v1_5", hash: signatureHash },
    ["verify"],
  );
  return crypto.subtle.verify(
    { name: "RSASSA-PKCS1-v1_5" },
    publicKey,
    decodeBase64(signature).buffer as ArrayBuffer,
    body,
  );
}

function alexaResponse(speech: string, shouldEndSession = true): Response {
  const response: Record<string, unknown> = {
    outputSpeech: { type: "PlainText", text: speech },
    shouldEndSession,
  };
  if (!shouldEndSession) {
    response.reprompt = {
      outputSpeech: { type: "PlainText", text: "What should I do next?" },
    };
  }
  return json({
    version: "1.0",
    response,
  });
}

async function dispatchCommand(broker: DurableObjectStub<CommandBroker>, envelope: CommandEnvelope): Promise<boolean> {
  const response = await broker.fetch("https://broker/command", {
    method: "POST",
    body: JSON.stringify(envelope),
    headers: { "content-type": "application/json" },
  });
  return response.status === 202;
}

async function handleAlexa(request: Request, env: Env, broker: DurableObjectStub<CommandBroker>): Promise<Response> {
  try {
    if (!env.ALEXA_SKILL_ID) {
      console.error("Alexa request rejected: ALEXA_SKILL_ID is not configured");
      return json({ error: "ALEXA_SKILL_ID is not configured" }, 503);
    }
    const body = await request.arrayBuffer();
    let parsed: AlexaRequestBody;
    try {
      parsed = JSON.parse(new TextDecoder().decode(body)) as AlexaRequestBody;
    } catch {
      console.warn("Alexa request rejected: invalid JSON");
      return json({ error: "invalid Alexa JSON" }, 400);
    }
    if (!(await verifyAlexaRequest(request, body, parsed, env.ALEXA_SKILL_ID))) {
      console.warn("Alexa request rejected: signature, timestamp, certificate, or skill ID check failed", {
        hasSignature256: Boolean(request.headers.get("Signature-256")),
        hasSignature: Boolean(request.headers.get("Signature")),
        hasCertificateUrl: Boolean(request.headers.get("SignatureCertChainUrl")),
        requestType: parsed.request?.type,
      });
      return json({ error: "invalid Alexa request" }, 400);
    }

    const type = parsed.request?.type;
    console.log("Alexa request verified", { requestType: type, requestId: parsed.request?.requestId });
    if (type === "LaunchRequest") return alexaResponse("NOVA is ready. What should I do?", false);
    if (type !== "IntentRequest") return alexaResponse("I did not understand that request.");

    const intent = parsed.request?.intent?.name;
    if (intent === "AMAZON.HelpIntent") return alexaResponse("Say, tell NOVA assistant to open Chrome.");
    if (intent === "AMAZON.CancelIntent" || intent === "AMAZON.StopIntent") return alexaResponse("Goodbye.");
    if (intent === "AMAZON.FallbackIntent") return alexaResponse("I did not understand that command.");

    if (intent !== "RunCommandIntent" && intent !== "CodexIntent") {
      return alexaResponse("I did not understand that command.");
    }
    const slotValue = parsed.request?.intent?.slots?.command?.value?.trim();
    if (!slotValue) return alexaResponse("Tell me what to do, for example, open Chrome.");
    const utterance = intent === "CodexIntent" ? `Codex ${slotValue}` : slotValue;
    const accepted = await dispatchCommand(broker, {
      id: parsed.request?.requestId ?? crypto.randomUUID(),
      utterance,
      requestedAt: new Date().toISOString(),
    });
    return alexaResponse(accepted ? "On it." : "Your computer is offline.", false);
  } catch (error) {
    console.error("Alexa handler exception", error instanceof Error ? error.message : "unknown error");
    // Keep the response valid for Alexa while the exception is diagnosed in
    // Worker logs. Do not include exception details in the spoken response.
    return alexaResponse("NOVA had a temporary backend error.");
  }
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const broker = env.COMMAND_BROKER.get(env.COMMAND_BROKER.idFromName("primary-pc"));

    if (url.pathname === "/health" && request.method === "GET") return json({ ok: true });

    // Accept the documented /alexa path plus the root/trailing-slash variants
    // that the Alexa console sometimes preserves when an endpoint is edited.
    // All variants still pass through the same signature and skill-ID checks.
    if (request.method === "POST" && (url.pathname === "/alexa" || url.pathname === "/alexa/" || url.pathname === "/")) {
      return handleAlexa(request, env, broker);
    }

    if (url.pathname === "/connect" && request.method === "GET") {
      if (!hasBearer(request, env.PC_TOKEN)) return json({ error: "unauthorized" }, 401);
      return broker.fetch(request);
    }

    if (url.pathname === "/command" && request.method === "POST") {
      if (!hasBearer(request, env.ALEXA_INGRESS_TOKEN)) return json({ error: "unauthorized" }, 401);
      let body: Partial<CommandEnvelope>;
      try {
        body = await request.json();
      } catch {
        return json({ error: "invalid JSON" }, 400);
      }
      if (typeof body.id !== "string" || typeof body.utterance !== "string" || body.utterance.length > 500) {
        return json({ error: "invalid command" }, 400);
      }
      const envelope: CommandEnvelope = {
        id: body.id,
        utterance: body.utterance.trim(),
        requestedAt: typeof body.requestedAt === "string" ? body.requestedAt : new Date().toISOString(),
      };
      return (await dispatchCommand(broker, envelope))
        ? json({ accepted: true }, 202)
        : json({ accepted: false, error: "PC offline" }, 503);
    }

    return json({ error: "not found" }, 404);
  },
};

export class CommandBroker extends DurableObject<Env> {
  private pcSocket: WebSocket | undefined;

  async fetch(request: Request): Promise<Response> {
    const url = new URL(request.url);
    if (url.pathname === "/connect") return this.handleConnect(request);
    if (url.pathname === "/command") return this.deliver(request);
    return json({ error: "not found" }, 404);
  }

  private handleConnect(request: Request): Response {
    if (request.headers.get("Upgrade") !== "websocket") return json({ error: "WebSocket required" }, 426);
    const pair = new WebSocketPair();
    const [client, server] = Object.values(pair);
    this.currentSocket()?.close(1012, "replaced by a newer PC connection");
    this.pcSocket = server;
    this.ctx.acceptWebSocket(server);
    return new Response(null, { status: 101, webSocket: client });
  }

  private async deliver(request: Request): Promise<Response> {
    const socket = this.currentSocket();
    if (!socket) return json({ accepted: false, error: "PC offline" }, 503);
    const command = await request.text();
    try {
      socket.send(command);
      return json({ accepted: true }, 202);
    } catch {
      this.pcSocket = undefined;
      return json({ accepted: false, error: "PC offline" }, 503);
    }
  }

  webSocketClose(socket: WebSocket): void {
    if (this.pcSocket === socket) this.pcSocket = undefined;
  }

  webSocketError(socket: WebSocket): void {
    if (this.pcSocket === socket) this.pcSocket = undefined;
  }

  private currentSocket(): WebSocket | undefined {
    // Hibernating Durable Objects may be reconstructed between commands. The
    // platform retains accepted sockets, while ordinary instance fields do not.
    return this.pcSocket ?? this.ctx.getWebSockets()[0];
  }
}
