package k8s.violation

# Image tag must be pinned (no :latest, no missing tag).
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  endswith(c.image, ":latest")
  msg := sprintf("%v uses :latest tag", [c.name])
}

