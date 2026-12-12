# syntax=docker/dockerfile:1
# Build via bake (it wires the contexts):
#   docker buildx bake                          # everything
#   COMPONENTS=86box docker buildx bake         # 86Box only, no QEMU
#   COMPONENTS=86box,simh,watcom docker buildx bake
#   docker buildx bake --print                  # show the resolved plan
# Components: qemu simh dosbox 86box retro68 verilator eda basilisk watcom
#             ps2sdk pcsx2 nxdk xemu
FROM base

# Internal caching apt proxy/mirror, e.g. APT_PROXY=http://host:3142. Set
# independently from Dockerfile.base's; a proxy baked into the base carries over.
ARG APT_PROXY=

# Comma-separated component list (or "all"); bake derives this from COMPONENTS.
ARG COMPONENTS=all
ENV COMPONENTS=${COMPONENTS}
RUN printf '%s\n' \
        '#!/bin/sh' \
        'case ",$COMPONENTS," in' \
        '  *,all,*|*,$1,*) exit 0 ;;' \
        '  *) exit 1 ;;' \
        'esac' \
        > /usr/local/bin/has-component && \
    chmod +x /usr/local/bin/has-component

# One apt layer for the union of the selected components' package lists.
RUN --mount=type=bind,source=docker,target=/docker \
    set -eux; \
    known="qemu simh dosbox 86box retro68 verilator eda basilisk watcom ps2sdk pcsx2 nxdk xemu"; \
    for c in $(echo "$COMPONENTS" | tr ',' ' '); do \
        case " all $known " in *" $c "*) ;; *) echo "unknown component: $c (known: $known)" >&2; exit 1 ;; esac; \
    done; \
    lists=""; \
    for c in $known; do \
        if has-component "$c" && [ -f "/docker/pkgs/$c.apt" ]; then lists="$lists /docker/pkgs/$c.apt"; fi; \
    done; \
    /docker/apt-install.sh $lists; \
    # so testlists can build their own patched QEMU (e.g. sb16_isapc_echo)
    if has-component qemu; then apt-get build-dep -y qemu-system-misc ninja || true; fi; \
    apt-get autoremove -y; \
    rm -rf /var/cache/apt /var/lib/apt/lists/*

# Pre-built component overlays (see header). Order is irrelevant.
COPY --from=ctx-qemu     / /
COPY --from=ctx-basilisk / /
COPY --from=ctx-86box    / /
COPY --from=ctx-pcsx2    / /
COPY --from=ctx-xemu     / /
COPY --from=ctx-retro68  / /
COPY --from=ctx-watcom   / /
COPY --from=ctx-ps2sdk   / /
COPY --from=ctx-nxdk     / /
RUN ldconfig

# Toolchain env, exported image-wide so a testlist's build.sh needs no
# per-project setup. Harmless when the component is absent (dirs just don't
# exist). wcl reads WATCOM/INCLUDE/PATH; nothing else on Linux consumes INCLUDE.
ENV WATCOM=/opt/watcom \
    INCLUDE=/opt/watcom/h \
    PS2DEV=/opt/ps2dev \
    PS2SDK=/opt/ps2dev/ps2sdk \
    GSKIT=/opt/ps2dev/gsKit \
    NXDK_DIR=/opt/nxdk
ENV PATH="/opt/watcom/binl64:/opt/ps2dev/bin:/opt/ps2dev/ee/bin:${PATH}"
