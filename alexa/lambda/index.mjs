import Alexa from "ask-sdk-core";
import { randomUUID } from "node:crypto";

const workerUrl = process.env.WORKER_COMMAND_URL;
const ingressToken = process.env.ALEXA_INGRESS_TOKEN;

async function submit(utterance, requestId) {
  if (!workerUrl || !ingressToken) throw new Error("Worker configuration is missing");
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 4_500);
  try {
    const response = await fetch(workerUrl, {
      method: "POST",
      signal: controller.signal,
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${ingressToken}`,
      },
      body: JSON.stringify({
        id: requestId || randomUUID(),
        utterance,
        requestedAt: new Date().toISOString(),
      }),
    });
    return response.status === 202;
  } finally {
    clearTimeout(timeout);
  }
}

const RunCommandIntentHandler = {
  canHandle(handlerInput) {
    const intent = Alexa.getIntentName(handlerInput.requestEnvelope);
    return Alexa.getRequestType(handlerInput.requestEnvelope) === "IntentRequest" &&
      (intent === "RunCommandIntent" || intent === "CodexIntent");
  },
  async handle(handlerInput) {
    const intent = Alexa.getIntentName(handlerInput.requestEnvelope);
    const slotValue = Alexa.getSlotValue(handlerInput.requestEnvelope, "command")?.trim();
    const command = intent === "CodexIntent" && slotValue ? `Codex ${slotValue}` : slotValue;
    if (!command) {
      return handlerInput.responseBuilder
        .speak("Tell me what to do, for example, open Chrome.")
        .reprompt("What should I ask your computer to do?")
        .getResponse();
    }
    try {
      const accepted = await submit(command, handlerInput.requestEnvelope.request.requestId);
      return handlerInput.responseBuilder
        .speak(accepted ? "On it. I will announce the result from your computer." : "Your computer is offline right now.")
        .getResponse();
    } catch (error) {
      console.error("Command relay unavailable", { name: error?.name });
      return handlerInput.responseBuilder.speak("I could not reach your computer relay.").getResponse();
    }
  },
};

const HelpIntentHandler = {
  canHandle(input) {
    return Alexa.getRequestType(input.requestEnvelope) === "IntentRequest" &&
      Alexa.getIntentName(input.requestEnvelope) === "AMAZON.HelpIntent";
  },
  handle(input) {
    return input.responseBuilder
      .speak("Try: tell desktop pilot to lock the computer, or ask Codex to summarize the current repository.")
      .getResponse();
  },
};

const ExitHandler = {
  canHandle(input) {
    const name = Alexa.getIntentName(input.requestEnvelope);
    return Alexa.getRequestType(input.requestEnvelope) === "IntentRequest" &&
      (name === "AMAZON.CancelIntent" || name === "AMAZON.StopIntent");
  },
  handle(input) { return input.responseBuilder.speak("Goodbye.").getResponse(); },
};

const FallbackHandler = {
  canHandle(input) {
    return Alexa.getRequestType(input.requestEnvelope) === "IntentRequest" &&
      Alexa.getIntentName(input.requestEnvelope) === "AMAZON.FallbackIntent";
  },
  handle(input) { return input.responseBuilder.speak("I did not understand that command.").getResponse(); },
};

const ErrorHandler = {
  canHandle() { return true; },
  handle(input, error) {
    console.error("Alexa request failed", { name: error?.name, message: error?.message });
    return input.responseBuilder.speak("Sorry, I had trouble with that.").getResponse();
  },
};

export const handler = Alexa.SkillBuilders.custom()
  .addRequestHandlers(RunCommandIntentHandler, HelpIntentHandler, ExitHandler, FallbackHandler)
  .addErrorHandlers(ErrorHandler)
  .lambda();
