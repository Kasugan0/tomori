# PostgreSQL and Python use the same Debian release to avoid musl/glibc mixing.
FROM ghcr.io/astral-sh/uv:0.8.14 AS uv_bin
FROM python:3.12.12-slim-bookworm AS config-runtime
COPY --from=uv_bin /uv /usr/local/bin/uv
COPY uv.lock /tmp/uv.lock
# Derive the transitive configuration dependency versions from the project lock.
RUN python -c 'import tomllib; p={x["name"]:x for x in tomllib.load(open("/tmp/uv.lock","rb"))["package"]}; seen=set(); todo=["pydantic-settings","pyyaml"]; exec("while todo:\n n=todo.pop()\n if n in seen: continue\n seen.add(n)\n todo.extend(d[\"name\"] for d in p[n].get(\"dependencies\",[]))"); open("/tmp/config-requirements.txt","w").write("".join(n+"=="+p[n]["version"]+"\n" for n in sorted(seen)))' \
    && uv pip install --system --no-deps -r /tmp/config-requirements.txt

FROM postgres:17.12-bookworm
COPY --from=config-runtime /usr/local /usr/local
COPY tomori/settings.py /opt/tomori/tomori/settings.py
COPY deploy/postgres/entrypoint-with-config.py /opt/tomori/entrypoint-with-config.py
ENV PYTHONPATH=/opt/tomori PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["python3", "/opt/tomori/entrypoint-with-config.py"]
CMD ["postgres"]
