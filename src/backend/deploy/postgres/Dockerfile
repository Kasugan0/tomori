# PostgreSQL and Python use the same Debian release to avoid musl/glibc mixing.
FROM ghcr.io/astral-sh/uv:0.13.12@sha256:9a080616fc96583cc7014041433121eec66b0e00d255a25b4d9ba81397716fbb AS uv_bin
FROM python:3.12.16-slim-bookworm@sha256:44cf1793efa7c7a476bb0f2cff81443f4a072c90c1cb127e2924933daa3e8c64 AS config-runtime
COPY --from=uv_bin /uv /usr/local/bin/uv
COPY uv.lock /tmp/uv.lock
# Derive configuration dependency versions and artifact hashes from the project lock.
RUN python -c 'import tomllib; p={x["name"]:x for x in tomllib.load(open("/tmp/uv.lock","rb"))["package"]}; seen=set(); todo=["pydantic-settings","pyyaml"]; exec("while todo:\n n=todo.pop()\n if n in seen: continue\n seen.add(n)\n todo.extend(d[\"name\"] for d in p[n].get(\"dependencies\",[]))"); open("/tmp/config-requirements.txt","w").write("".join(n+"=="+p[n]["version"]+"".join(" --hash="+a["hash"] for a in [*p[n].get("wheels",[]),*([p[n]["sdist"]] if "sdist" in p[n] else [])])+"\n" for n in sorted(seen)))' \
    && uv pip install --system --no-deps --require-hashes -r /tmp/config-requirements.txt
# This runtime only resolves PostgreSQL configuration; it does not provide GUI, NIS, tests, or package installation.
RUN rm -rf /usr/local/lib/python3.12/tkinter /usr/local/lib/python3.12/idlelib \
        /usr/local/lib/python3.12/turtledemo /usr/local/lib/python3.12/turtle.py \
        /usr/local/lib/python3.12/test /usr/local/lib/python3.12/ensurepip \
        /usr/local/lib/python3.12/site-packages/pip \
        /usr/local/lib/python3.12/site-packages/pip-*.dist-info \
        /usr/local/lib/python3.12/lib-dynload/_tkinter.*.so \
        /usr/local/lib/python3.12/lib-dynload/nis.*.so \
        /usr/local/lib/python3.12/lib-dynload/_test*.so \
        /usr/local/lib/python3.12/lib-dynload/_ctypes_test.*.so

FROM postgres:17.12-bookworm@sha256:1eff563f6c868b9b433566e9f3cf6e5c79fbd3b95bf70ec7277d376cdbfc50d7
COPY --from=config-runtime /usr/local/bin/python3.12 /opt/tomori-python/bin/python3.12
COPY --from=config-runtime /usr/local/lib/libpython3.12.so.1.0 /opt/tomori-python/lib/libpython3.12.so.1.0
COPY --from=config-runtime /usr/local/lib/python3.12 /opt/tomori-python/lib/python3.12
RUN ln -s python3.12 /opt/tomori-python/bin/python3
COPY tomori/settings.py /opt/tomori/tomori/settings.py
COPY deploy/postgres/entrypoint-with-config.py /opt/tomori/entrypoint-with-config.py
ENV PATH="/opt/tomori-python/bin:$PATH" PYTHONPATH=/opt/tomori PYTHONDONTWRITEBYTECODE=1
ENTRYPOINT ["/opt/tomori-python/bin/python3.12", "/opt/tomori/entrypoint-with-config.py"]
CMD ["postgres"]
