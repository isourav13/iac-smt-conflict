# Same workload, Terraform spelling: the resource label names the service and
# the quantities are quoted strings.
resource "kubernetes_deployment" "cartservice" {
  metadata {
    name = "cartservice"
  }

  spec {
    replicas = 4

    template {
      spec {
        container {
          name  = "server"
          image = "gcr.io/google-samples/microservices-demo/cartservice:v0.8.0"

          resources {
            requests = {
              cpu    = "300m"
              memory = "96Mi"
            }
            limits {
              cpu    = "750m"
              memory = "192Mi"
            }
          }
        }
      }
    }
  }
}

locals {
  redis_cart_max_clients = 100
}
