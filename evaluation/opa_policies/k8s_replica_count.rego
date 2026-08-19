package k8s.violation

# At least 1 replica.
violation[msg] {
  input.kind == "Deployment"
  input.spec.replicas < 1
  msg := sprintf("deployment %v has <1 replica", [input.metadata.name])
}

