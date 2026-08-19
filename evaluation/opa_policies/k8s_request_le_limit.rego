package k8s.violation

# Request must not exceed limit (CPU).
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  req := to_number(trim_suffix(c.resources.requests.cpu, "m"))
  lim := to_number(trim_suffix(c.resources.limits.cpu, "m"))
  req > lim
  msg := sprintf("%v cpu request %v exceeds limit %v", [c.name, req, lim])
}

# Request must not exceed limit (memory, Mi).
violation[msg] {
  input.kind == "Deployment"
  c := input.spec.template.spec.containers[_]
  req := to_number(trim_suffix(c.resources.requests.memory, "Mi"))
  lim := to_number(trim_suffix(c.resources.limits.memory, "Mi"))
  req > lim
  msg := sprintf("%v mem request %v exceeds limit %v", [c.name, req, lim])
}

