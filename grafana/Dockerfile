FROM grafana/grafana-oss:13.0.2

# Grafana OSS has no custom stylesheet setting. Add navigation CSS to the
# template supplied by this official image. Only the build uses root.
USER 0
COPY overview-nav.css /tmp/overview-nav.css
RUN test "$(grep -c '</head>' /usr/share/grafana/public/views/index.html)" = 1 \
 && awk 'index($0, "</head>") { print "<style id=sqlobs-overview-nav>"; while ((getline line < "/tmp/overview-nav.css") > 0) print line; print "</style>" } { print }' /usr/share/grafana/public/views/index.html > /tmp/index.html \
 && cat /tmp/index.html > /usr/share/grafana/public/views/index.html \
 && rm /tmp/index.html /tmp/overview-nav.css
USER 472
