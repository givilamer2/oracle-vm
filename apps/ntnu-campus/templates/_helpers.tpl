{{/*
Validate the release marker and return the 40-character git sha.
The game image is pushed last by the publish workflow, so its tag proves that
both the API and game images exist for that commit.
*/}}
{{- define "ntnu-campus.releaseSha" -}}
{{- $tag := required "release.tag is required" .Values.release.tag -}}
{{- if not (regexMatch "^[a-f0-9]{40}-game$" $tag) -}}
{{- fail (printf "release.tag must be a full 40-character git sha followed by -game (got %q)" $tag) -}}
{{- end -}}
{{- trimSuffix "-game" $tag -}}
{{- end -}}

{{- define "ntnu-campus.labels" -}}
app.kubernetes.io/part-of: ntnu-campus
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
{{- end -}}
