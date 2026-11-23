FROM python:3.13-slim@sha256:6771159cd4fa5d9bba1258caf0b82e6b73458c694d178ad97c5e925c2d0e1a91

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PORT=8092

RUN addgroup --system --gid 10001 arol \
    && adduser --system --uid 10001 --ingroup arol --home /nonexistent --no-create-home arol

COPY --chown=arol:arol retrieval ./retrieval
COPY --chown=arol:arol server.py ./

COPY --from=auth --chown=arol:arol arol_ai/service_tokens.py ./arol_ai/service_tokens.py
RUN pip install --no-cache-dir pyjwt==2.13.0 cryptography==47.0.0 cffi==2.1.1 pycparser==3.12

USER 10001:10001

EXPOSE 8092

CMD ["python", "server.py"]
