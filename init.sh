#!/bin/bash


# TERRAFORM 
yum install -y yum-utils 
yum-config-manager --add-repo https://rpm.releases.hashicorp.com/AmazonLinux/hashicorp.repo 
yum install -y terraform-1.14.3

terraform --version 

# TERRAGRUNT 
TG_VERSION="0.93.8"
curl -L \
  "https://github.com/gruntwork-io/terragrunt/releases/download/v${TG_VERSION}/terragrunt_linux_amd64" \
  -o /usr/local/bin/terragrunt
chmod +x /usr/local/bin/terragrunt

terragrunt --version

# AWS CLI
yum install -y awscli

# Kubectl 
curl -LO "https://dl.k8s.io/release/$(curl -L -s https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl"
install -o root -g root -m 0755 kubectl /usr/local/bin/kubectl
kubectl version --client