# Jenkins for this project, configured from casc.yaml (no setup wizard, no clicking).
# Has the tools the Jenkinsfile calls on the controller: docker CLI (+ buildx, so builds use
# BuildKit and its cache; the bare static CLI falls back to the slow legacy builder), kubectl,
# ansible-playbook.
FROM jenkins/jenkins:2.541.3-lts-jdk17

USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends python3 python3-venv curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*
RUN curl -fsSL https://download.docker.com/linux/static/stable/x86_64/docker-27.3.1.tgz \
      | tar xz -C /tmp \
 && mv /tmp/docker/docker /usr/local/bin/docker && rm -rf /tmp/docker \
 && mkdir -p /usr/local/lib/docker/cli-plugins \
 && curl -fsSLo /usr/local/lib/docker/cli-plugins/docker-buildx \
      https://github.com/docker/buildx/releases/download/v0.19.3/buildx-v0.19.3.linux-amd64 \
 && chmod +x /usr/local/lib/docker/cli-plugins/docker-buildx \
 && curl -fsSLo /usr/local/bin/kubectl https://dl.k8s.io/release/v1.31.4/bin/linux/amd64/kubectl \
 && chmod +x /usr/local/bin/kubectl
# The playbooks use kubernetes.core (k8s, helm, kustomize), which needs the Kubernetes Python
# client in the same venv Ansible runs its modules with, and helm for the vault role.
RUN python3 -m venv /opt/ansible \
 && /opt/ansible/bin/pip install --no-cache-dir ansible-core==2.17.7 kubernetes==31.0.0 \
 && ln -s /opt/ansible/bin/ansible-playbook /usr/local/bin/ansible-playbook \
 && /opt/ansible/bin/ansible-galaxy collection install -p /usr/share/ansible/collections \
      kubernetes.core:==5.0.0 community.general:==10.1.0 \
 && curl -fsSL https://get.helm.sh/helm-v3.16.3-linux-amd64.tar.gz | tar xz -C /tmp \
 && mv /tmp/linux-amd64/helm /usr/local/bin/helm && rm -rf /tmp/linux-amd64
ENV ANSIBLE_PYTHON_INTERPRETER=/opt/ansible/bin/python

COPY plugins.txt /usr/share/jenkins/ref/plugins.txt
RUN jenkins-plugin-cli --plugin-file /usr/share/jenkins/ref/plugins.txt
COPY casc.yaml /usr/share/jenkins/ref/casc.yaml
ENV CASC_JENKINS_CONFIG=/usr/share/jenkins/ref/casc.yaml \
    JAVA_OPTS="-Djenkins.install.runSetupWizard=false"
# Stays root: it drives the host's Docker through the mounted socket. Local/demo Jenkins only.
