package k8s.violation

# Require CPU + memory limits on every container.
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  not c.resources.limits.cpu
  msg := sprintf("container %v missing cpu limit", [c.name])
}
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  not c.resources.limits.memory
  msg := sprintf("container %v missing memory limit", [c.name])
}

