package k8s.violation

violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  not c.resources.requests.cpu
  msg := sprintf("container %v missing cpu request", [c.name])
}
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  not c.resources.requests.memory
  msg := sprintf("container %v missing memory request", [c.name])
}

