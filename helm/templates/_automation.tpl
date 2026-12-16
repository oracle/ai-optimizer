{{- define "ai-optimizer.automation.sandboxEnv" -}}
{{- $sandbox := .Values.server.automation.kubernetesSandbox -}}
{{- if $sandbox.enabled }}
- name: AIO_AUTOMATION_KUBERNETES_RUNNER_ENABLED
  value: "true"
- name: AIO_AUTOMATION_KUBERNETES_NETWORK_ENFORCED
  value: {{ $sandbox.networkEnforced | quote }}
- name: AIO_AUTOMATION_KUBERNETES_ISOLATED_NAMESPACE
  value: {{ $sandbox.isolatedNamespace | quote }}
- name: AIO_AUTOMATION_KUBERNETES_RESTRICTED_NAMESPACE
  value: {{ $sandbox.restrictedNamespace | quote }}
- name: AIO_AUTOMATION_KUBERNETES_NODE_LABEL
  value: {{ $sandbox.nodeLabel | quote }}
- name: AIO_AUTOMATION_KUBERNETES_POD_PIDS_LIMIT
  value: {{ $sandbox.podPidsLimit | quote }}
{{- end }}
{{- end }}
