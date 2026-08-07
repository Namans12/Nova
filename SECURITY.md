# Security boundary

Speech is an untrusted input channel. A person in the room, a speaker playing
a video, or an Alexa misrecognition can submit a command. Treat this project as
a remote-control plane, not as a shell or an unattended coding agent.

The included dispatcher accepts a small named-action allowlist. Pi/Codex is
read-only and limited to `VOICE_WORKSPACE`; it never receives an instruction
to run arbitrary shell commands. Keep `ENABLE_PI_AGENT=false` until the
transport and device authentication are working.

Before adding an action:

1. Make it a named intent with fixed parameters, never a speech-to-shell pass-through.
2. Require a local confirmation for changes, deletion, credential use, payment,
   publishing, shutdown, or external communication.
3. Keep secrets in Cloudflare/AWS secret stores and the PC's `.env`, never in
   source, session logs, or Alexa speech responses.
4. Review Windows Firewall rules for the Home Mini media server. It must be LAN-only.
5. Rotate both relay secrets if a machine, deployment log, or configuration
   export might have exposed one.

The direct Alexa HTTPS endpoint validates Alexa's `Signature-256`, certificate
URL, request timestamp, and configured Skill ID before forwarding commands.
Keep `ALEXA_SKILL_ID` in a Worker secret and configure it before enabling the
skill.
