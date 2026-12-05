# JARVIS Phone Link for Android

This companion uses the Android SIM and carrier. It does not use Twilio or a
cloud calling provider. It must be selected as the Android default phone app
for JARVIS to observe and control incoming cellular calls.

## Pair and enable

1. Install and start JARVIS on the PC. In **Remote Control**, generate a fresh
   one-time pairing code.
2. Keep the phone and PC on the same trusted LAN, or connect both to the same
   Tailscale network. For Tailscale, enter the PC's `100.x.x.x` address and
   port `8000` when JARVIS dashboard HTTPS is off.
3. Enter that dashboard URL and the one-time code in the Android app, then tap
   **Pair phone**.
4. Grant call, contact, and notification permissions. Set **JARVIS Phone Link**
   as the default phone app, then tap **Start phone link**. Android keeps a
   visible notification while the background connection is active.

The app stores its persistent pairing token with Android Keystore-backed
encrypted preferences. The one-time pairing code is consumed by the dashboard.
Use **Revoke devices** in the JARVIS dashboard if the phone is lost.
The dashboard currently keeps paired-device sessions in process memory, so
generate a fresh code and pair again after JARVIS itself is restarted.

## Behavior and limitations

- Say “call [contact]” or provide a phone number. Contact names are resolved on
  the phone; contacts with multiple numbers require specifying a number.
- An incoming SIM call is shown by Android and reported to JARVIS, which asks
  whether to answer, say busy, or decline. Answer and decline use Android's
  Telecom call controls.
- “Busy” answers the call, switches to speakerphone, attempts its built-in
  spoken message, then hangs up. Android/carrier audio routing is not consistent,
  so the caller may not hear it. Do not rely on this for urgent or private calls.
- iPhone cannot monitor or answer ordinary SIM calls. A connected dashboard on
  iPhone can show an outgoing number as a user-tapped `tel:` link; contact names
  must be dialed manually.
- For remote use, keep Tailscale connected on both devices. Do not port-forward
  the dashboard to the public internet. The Android app accepts HTTPS with a
  system-trusted certificate, and private LAN/Tailscale HTTP addresses; the
  dashboard's self-signed HTTPS certificate is not trusted automatically by
  Android.

## Build

Open this directory in Android Studio with JDK 17 and Android SDK 35 installed,
then build the `app` debug variant. The current JARVIS development environment
does not have Java, Gradle, or the Android SDK, so a native APK build could not
be run here.
