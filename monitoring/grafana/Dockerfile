FROM grafana/grafana:11.2.0

USER root

ENV GF_PATHS_PROVISIONING=/usr/share/grafana/conf/provisioning

COPY provisioning /usr/share/grafana/conf/provisioning
COPY alerting /alerting

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 3000
ENTRYPOINT ["/entrypoint.sh"]
