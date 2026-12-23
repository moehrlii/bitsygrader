{{- define "bitsygrader.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 53 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 53 | trimSuffix "-" -}}
{{- end -}}
{{- end }}

{{- define "bitsygrader.selectorLabels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "bitsygrader.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{ include "bitsygrader.selectorLabels" . }}
{{- end }}

{{- /* Base URL of the Hub without a trailing slash, empty for "/" */}}
{{- define "bitsygrader.hubPrefix" -}}
{{- with trimAll "/" .Values.hub.baseUrl }}/{{ . }}{{ end -}}
{{- end }}

{{- define "bitsygrader.servicePrefix" -}}
{{ include "bitsygrader.hubPrefix" . }}/services/{{ .Values.hub.serviceName }}/
{{- end }}
