{{/* "true" when a domain, ACME email and Cloudflare token are all configured, else "" (falsy). */}}
{{- define "ctf-edge.tls" -}}
{{- if and .Values.domain .Values.acme.cloudflare .Values.acme.email }}true{{ end -}}
{{- end -}}
{{- define "ctf-edge.issuer" -}}
{{- if .Values.acme.staging }}letsencrypt-staging{{ else }}letsencrypt{{ end -}}
{{- end -}}
{{/* Parent domain of .Values.domain: ctf.example.com -> example.com. A two-label domain is its own root.
     Multi-label public suffixes (example.co.uk) are not detected: set grafana.host explicitly there. */}}
{{- define "ctf-edge.rootDomain" -}}
{{- $labels := splitList "." .Values.domain -}}
{{- if gt (len $labels) 2 }}{{ rest $labels | join "." }}{{ else }}{{ .Values.domain }}{{ end -}}
{{- end -}}
{{/* Grafana hostname: grafana.host, else <subdomain>.<root domain> (grafana.example.com). */}}
{{- define "ctf-edge.grafanaHost" -}}
{{- .Values.grafana.host | default (printf "%s.%s" .Values.grafana.subdomain (include "ctf-edge.rootDomain" .)) -}}
{{- end -}}
