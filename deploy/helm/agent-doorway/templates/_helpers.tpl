{{- define "doorway.name" -}}agent-doorway{{- end -}}
{{- define "doorway.fullname" -}}{{ .Release.Name }}-agent-doorway{{- end -}}
{{- define "doorway.labels" -}}
app.kubernetes.io/name: {{ include "doorway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}
{{- define "doorway.selector" -}}
app.kubernetes.io/name: {{ include "doorway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: gateway
{{- end -}}
{{- define "doorway.migrateLabels" -}}
app.kubernetes.io/name: {{ include "doorway.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: migrate
{{- end -}}
{{- define "doorway.podSecurity" -}}
runAsNonRoot: true
runAsUser: 10001
runAsGroup: 10001
fsGroup: 10001
seccompProfile:
  type: RuntimeDefault
{{- end -}}
{{- define "doorway.containerSecurity" -}}
allowPrivilegeEscalation: false
readOnlyRootFilesystem: true
capabilities:
  drop: ["ALL"]
{{- end -}}
{{- define "doorway.secretEnv" -}}
- name: DOORWAY_DATABASE_URL
  valueFrom:
    secretKeyRef: {name: {{ .Values.existingSecret }}, key: database-url}
- name: DOORWAY_REDIS_URL
  valueFrom:
    secretKeyRef: {name: {{ .Values.existingSecret }}, key: redis-url}
{{- end -}}
