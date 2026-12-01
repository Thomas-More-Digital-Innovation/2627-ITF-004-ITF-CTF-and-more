{{/* "true" when a domain, ACME email and Cloudflare token are all configured, else "" (falsy). */}}
{{- define "ctf-edge.tls" -}}
{{- if and .Values.domain .Values.acme.cloudflare .Values.acme.email }}true{{ end -}}
{{- end -}}
{{- define "ctf-edge.issuer" -}}
{{- if .Values.acme.staging }}letsencrypt-staging{{ else }}letsencrypt{{ end -}}
{{- end -}}
