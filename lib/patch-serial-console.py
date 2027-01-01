#!/usr/bin/env python3
"""Patch installer backend scripts for the serial-console ISO variant.

The stock Netgate installer configures the INSTALLED system for a serial
console only when "Console Serial" is enabled in the installer's advanced
options (SERIAL_CONSOLE is then passed to the backends with -s).  On a
device whose only console is serial (VT100 terminal etc.) that checkbox is
easy to miss: SERIAL_CONSOLE stays empty, the target is installed without
any console settings and the console goes silent after the installation
completes.

This patch makes both backends default an empty SERIAL_CONSOLE to "serial":

  * backend/pfSense-install: the target then gets the
    pfSense-default-config-serial package and pfSense_install() receives
    -s serial.  (This also repairs an upstream typo: a missing "&&" made
    an empty SERIAL_CONSOLE produce a dangling "-s" argument that
    pfSense_install()'s getopts silently dropped.)
  * backend/pfSense-post-install: serial_setup() always runs and writes
    boot_serial/comconsole_speed/console="comconsole,vidconsole" plus
    hint.uart.0.flags="0x10" into the target's loader.conf, "-S115200 -h"
    into boot.config, touches cf/conf/enableserial_force and sets
    enableserial + serialspeed=115200 in the target's config.xml.

    The hint.uart.0.flags="0x10" (UART_FLAGS_CONSOLE) line is essential:
    without a UART flagged as the kernel console, the FreeBSD loader
    still prints on the serial port (boot_serial/comconsole_speed are
    honoured by loader) but the kernel never attaches comconsole, so the
    console goes silent right after the loader messages -- exactly the
    "boot completes but nothing is shown" symptom on VT100 devices.
    "-h" (instead of the stock "-D" dual console) forces the loader onto
    the serial port as well, matching the proven memstick variant
    (lib/patch-serial.sh).

An explicitly chosen console type (serial, serial-only, efi) still takes
precedence; only the empty case is defaulted.

Usage: patch-serial-console.py <install|post-install> <src> <dst>
       (src and dst may be the same file; the input is read fully first)
"""
import sys

PATCHES = {
    "install": [
        (
            '[ -n "${SERIAL_CONSOLE}" ]\n    SERIAL_ARG="-s ${SERIAL_CONSOLE}"',
            '# Serial ISO build: default to serial when the installer did not\n'
            '# pass -s, so the installed system always gets a serial console.\n'
            '# (Also fixes the upstream missing "&&" which turned an empty\n'
            '# SERIAL_CONSOLE into a dangling "-s" that getopts dropped.)\n'
            '[ -n "${SERIAL_CONSOLE}" ] || SERIAL_CONSOLE="serial"\n'
            'SERIAL_ARG="-s ${SERIAL_CONSOLE}"',
            "SERIAL_ARG default",
        ),
    ],
    "post-install": [
        (
            '\t# Setup the legacy serial console if necessary.\n'
            '\t[ -n "${SERIAL_CONSOLE}" ] && \\\n'
            '\t    serial_setup -d "${_destdir}" -t "${SERIAL_CONSOLE}"',
            '\t# Setup the legacy serial console if necessary.\n'
            '\t# Serial ISO build: default to serial when the installer did\n'
            '\t# not pass -s, so the target always gets a serial console.\n'
            '\t[ -n "${SERIAL_CONSOLE}" ] || SERIAL_CONSOLE="serial"\n'
            '\tserial_setup -d "${_destdir}" -t "${SERIAL_CONSOLE}"',
            "serial_setup default",
        ),
        (
            # serial_setup(): for serial/serial-only use the dual fallback
            # console list and flag UART0 as the kernel console.
            '\t"serial"|"serial-only")\n'
            '\t\t_comconsole="comconsole"\n'
            '\t\t;;\n'
            '\tesac\n'
            '\tif [ -n "${_comconsole}" ] && [ "${ARCH}" = "amd64" ]; then\n'
            '\t\t/bin/cat << EOF >> "${_loaderconf}"\n'
            'console="${_comconsole}"\n'
            'EOF\n'
            '\tfi\n',
            '\t"serial"|"serial-only")\n'
            '\t\t_comconsole="comconsole,vidconsole"\n'
            '\t\t;;\n'
            '\tesac\n'
            '\tif [ -n "${_comconsole}" ] && [ "${ARCH}" = "amd64" ]; then\n'
            '\t\t/bin/cat << EOF >> "${_loaderconf}"\n'
            'console="${_comconsole}"\n'
            'EOF\n'
            '\t\tcase "${_comconsole}" in\n'
            '\t\tcomconsole*)\n'
            '\t\t\t# Mark UART0 as the kernel console (UART_FLAGS_CONSOLE);\n'
            '\t\t\t# without it the kernel never attaches comconsole and\n'
            '\t\t\t# the console stays silent after the loader messages.\n'
            '\t\t\techo \'hint.uart.0.flags="0x10"\' >> "${_loaderconf}"\n'
            '\t\t\t;;\n'
            '\t\tesac\n'
            '\tfi\n',
            "serial_setup kernel console hint",
        ),
        (
            # boot.config: "serial" gets the same forced-serial "-h" as
            # "serial-only" (stock uses "-D" dual console).
            '\telif [ "${_type}" = "serial-only" ]; then\n',
            '\telif [ "${_type}" = "serial-only" ] || [ "${_type}" = "serial" ]; then\n',
            "boot.config -h for serial",
        ),
        (
            # Create loader.conf.local to ensure serial console settings persist
            # even after runtime setup_loader_settings() rewrites loader.conf.
            '\t# Force the serial console in pfSense.\n'
            '\t/usr/bin/touch "${_destdir}/cf/conf/enableserial_force"\n'
            '\n'
            '\t/usr/local/bin/xml ed -L -P -d "pfSense/system/serialspeed" \\\n',
            '\t# Force the serial console in pfSense.\n'
            '\t/usr/bin/touch "${_destdir}/cf/conf/enableserial_force"\n'
            '\n'
            '\t# Create loader.conf.local to ensure serial console settings persist\n'
            '\t# (this file is NOT overwritten by runtime setup_loader_settings()).\n'
            '\t_loaderconf_local="${_destdir}/boot/loader.conf.local"\n'
            '\t/bin/cat << EOF > "${_loaderconf_local}"\n'
            'boot_multicons="YES"\n'
            'boot_serial="YES"\n'
            'console="comconsole,vidconsole"\n'
            'comconsole_speed="115200"\n'
            'hint.uart.0.flags="0x10"\n'
            'EOF\n'
            '\n'
            '\t/usr/local/bin/xml ed -L -P -d "pfSense/system/serialspeed" \\\n',
            "loader.conf.local for persistence",
        ),
    ],
}


def main():
    if len(sys.argv) != 4 or sys.argv[1] not in PATCHES:
        print("usage: patch-serial-console.py <install|post-install> <src> <dst>",
              file=sys.stderr)
        return 1
    mode, src, dst = sys.argv[1], sys.argv[2], sys.argv[3]
    s = open(src).read()
    for old, new, name in PATCHES[mode]:
        if old not in s:
            print(f"anchor not found: {name}", file=sys.stderr)
            return 1
        s = s.replace(old, new, 1)
    open(dst, "w").write(s)
    return 0


if __name__ == "__main__":
    sys.exit(main())