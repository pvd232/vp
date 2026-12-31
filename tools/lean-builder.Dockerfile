# Extend the pinned regional builder when a locked Python wheel compiles Lean.
# Keep the compiler on the cloud builder, outside all worker archives.
ARG BUILDER
FROM ${BUILDER}
ARG TOOLCHAIN
RUN test -n "$TOOLCHAIN" && mkdir /opt/lean && \
    HOME=/opt/lean bash /opt/vp/install_lean.sh "$TOOLCHAIN" && \
    ln -s "$(HOME=/opt/lean /opt/lean/.elan/bin/lean --print-prefix)" /opt/lean/current
ENV PATH="/opt/lean/current/bin:${PATH}"
RUN runuser -u runner -- lake --version && runuser -u runner -- lean --version
