# The analysis sandbox. Model-written code runs here and nowhere else.
#
# Pinned deliberately: reproducibility means a run replayed in six months must
# execute against the same library versions it did today. Bumping any pin is a
# decision, so it changes the image tag.
FROM python:3.12-slim-bookworm

# Non-root. Combined with --read-only and a tmpfs /artifacts, the container has
# nowhere writable except the artifacts directory.
RUN groupadd --gid 10001 sandbox \
 && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin sandbox

# No pip cache, no compiler left behind.
RUN pip install --no-cache-dir \
        "polars==1.17.1" \
        "pandas==2.2.3" \
        "numpy==2.1.3" \
        "scipy==1.14.1" \
        "statsmodels==0.14.4" \
        "scikit-learn==1.5.2" \
        "pyarrow==18.1.0" \
        "duckdb==1.1.3" \
        "matplotlib==3.9.3" \
 && find /usr/local -name '__pycache__' -type d -prune -exec rm -rf {} + \
 && rm -rf /root/.cache

# Headless matplotlib: without this it tries to find a display and warns.
ENV MPLBACKEND=Agg \
    MPLCONFIGDIR=/tmp/mpl \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp

WORKDIR /work
USER sandbox

# Overridden per run; present so `docker run <image>` alone does nothing useful.
ENTRYPOINT ["python"]
CMD ["-c", "print('aid sandbox image; supply a script')"]
