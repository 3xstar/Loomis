"""Public desktop release identity. Importing this module never opens a profile."""
VERSION = "1.2.0"
PRERELEASE = "beta.1"
RELEASE = f"{VERSION}-{PRERELEASE}" if PRERELEASE else VERSION
WINDOW_TITLE = f"Loomis {VERSION} {PRERELEASE.replace('.', ' ').title()}" if PRERELEASE else "Loomis"
PROFILE_FOLDER = "Loomis-Beta" if PRERELEASE else "Loomis"
