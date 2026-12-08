# Nightly encrypted backups of Postgres and /data to S3-compatible storage.
# Holds only the public age key; decrypting a backup requires the private key kept off this server.
FROM alpine:3.25

RUN apk add --no-cache \
      age \
      bash \
      ca-certificates \
      postgresql17-client \
      rclone \
      tar

COPY backup.sh /usr/local/bin/backup.sh
RUN chmod 755 /usr/local/bin/backup.sh

ENTRYPOINT ["/usr/local/bin/backup.sh"]
CMD ["schedule"]
