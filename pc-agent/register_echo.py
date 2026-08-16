"""One-time, interactive Echo registration for task #10's proactive-speech
path (aioamazondevices). RUN THIS YOURSELF, DIRECTLY, IN YOUR OWN TERMINAL:

    pc-agent\\.venv\\Scripts\\python.exe register_echo.py

You will be prompted for your Amazon email, password, and (after Amazon
emails/texts you one) a one-time OTP code -- typed directly into THIS
terminal, never sent anywhere else, never stored anywhere. NOVA itself, and
no agent working on this codebase, ever sees or handles that password: it is
used exactly once, in this one interactive run, to complete the login
handshake -- confirmed by reading aioamazondevices' own source
(login.py:372, login_mode_stored_data() never touches it again). What
survives afterward is a bundle of session tokens (access/refresh tokens +
cookies), written to echo-login-data.json next to this script -- gitignored,
and that file is the only thing voice_pc_agent/echo_server.py reads from
then on to actually speak/announce through your Echo.

Marketplace note (task #10 research, 2026-08-08): this library has a live,
unresolved bug (github.com/chemelli74/aioamazondevices issue #1011) where
login is hardcoded to amazon.com regardless of account region. Confirmed
with the owner this account is a .com/US account, so it should work as-is;
if login 404s before ever reaching the OTP prompt, that open bug is why.
"""
from __future__ import annotations

import asyncio
import getpass
import json
from pathlib import Path

from aiohttp import ClientSession

from aioamazondevices.api import AmazonEchoApi

LOGIN_DATA_PATH = Path(__file__).resolve().parent / "echo-login-data.json"


async def main() -> None:
    if LOGIN_DATA_PATH.exists():
        print(f"{LOGIN_DATA_PATH} already exists.")
        answer = input("Registering again will overwrite it. Continue? [y/N] ").strip().lower()
        if answer != "y":
            print("Cancelled.")
            return

    email = input("Amazon email: ").strip()
    password = getpass.getpass("Amazon password (not shown, not stored): ")

    async with ClientSession() as session:
        api = AmazonEchoApi(client_session=session, login_email=email, login_password=password)
        print("\nSubmitting login... Amazon will send you a one-time code (email, SMS, or authenticator app).")
        otp_code = input("OTP code: ").strip()
        login_data = await api.login.login_mode_interactive(otp_code)

        devices = await api.get_devices_data()
        print(f"\nRegistered. Found {len(devices)} device(s):")
        for device in devices.values():
            print(f"  - {device.account_name!r} ({device.device_family}, serial={device.serial_number})")

    LOGIN_DATA_PATH.write_text(json.dumps(login_data, indent=2))
    print(f"\nSaved session tokens to {LOGIN_DATA_PATH}. Your password was not stored anywhere.")
    print("voice_pc_agent/echo_server.py will use this file from now on -- no need to run this again")
    print("unless the tokens expire or you revoke access from your Amazon account.")


if __name__ == "__main__":
    asyncio.run(main())
