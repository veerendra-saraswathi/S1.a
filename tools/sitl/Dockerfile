# ArduCopter SITL: the real ArduPilot flight code, flying a simulated quadcopter.
#
# The binary is ArduPilot's own stable SITL build for Linux x86_64, statically linked,
# so the image needs nothing but a shell to resolve the gateway's address. Both
# downloads are pinned by SHA-256; a changed file fails the build rather than running.
#
#   docker build -t s1a-sitl-copter tools/sitl        (or: make sitl-image)
#
# To move to a newer stable build, update both URLs and digests together. The params
# file comes from the commit the binary was built from, which git-version.txt beside the
# binary names. The URL names the version: plain "stable" moves on with every release.
# ArduPilot can still rebuild the newest release in place, as it did on 2026-12-19: if
# the digest fails, check that git-version.txt names the same commit, then update it.
FROM debian:bookworm-slim

# ArduCopter 4.7.3, rebuilt 2026-12-19 from ardupilot@d9c5097c.
ADD --checksum=sha256:37e8502e9dd7ed19f4e825c37e2992f4128d41f1cc92837c1dc07a172b62cb1e \
    https://firmware.ardupilot.org/Copter/stable-4.7.3/SITL_x86_64_linux_gnu/arducopter /sitl/arducopter
# ArduPilot's default SITL parameters for a copter, from the same commit.
ADD --checksum=sha256:5e01345b45d1c6190b28bece5638bbdd4cf1cce35e05bbbf480ab24d2b51aa0e \
    https://raw.githubusercontent.com/ArduPilot/ardupilot/d9c5097c3d8333435712ffed86bca8ce00c4bb46/Tools/autotest/default_params/copter.parm /sitl/copter.parm
COPY streams.parm entrypoint.sh /sitl/
# ADD saves a downloaded file as 0600, which the unprivileged user could not read.
RUN chmod 0755 /sitl/arducopter /sitl/entrypoint.sh \
 && chmod 0644 /sitl/copter.parm /sitl/streams.parm \
 && useradd --system --home-dir /var/lib/sitl --create-home sitl

USER sitl
WORKDIR /var/lib/sitl
# SERIAL1: the control port the flight script connects to. SERIAL2: a second telemetry
# port, for the gateway's TCP input. SERIAL0 sends to the gateway over UDP.
EXPOSE 5762 5763
ENTRYPOINT ["/sitl/entrypoint.sh"]
