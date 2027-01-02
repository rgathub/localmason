# A build image for Java: the JDK 25, a long-term release, and Maven. docs/projects.md has entries for
# Maven and Gradle projects.
#   docker build -t localmason-java images/java
#
# LocalMason runs it as 64000:64000, which has no entry in /etc/passwd, with a read-only root. Java
# then takes its home folder from HOME, and the entries put the downloads in /cache.
# Base images are named by tag, so a rebuild can get newer ones.
FROM eclipse-temurin:25.0.5.1_2-jdk-noble AS maven
# ADD, as the image has neither curl nor wget. The checksum is the one that Apache publishes.
ADD https://repo1.maven.org/maven2/org/apache/maven/apache-maven/3.10.3/apache-maven-3.10.3-bin.tar.gz /tmp/maven.tar.gz
RUN echo "7d3df2acfb4fd2a6e0e2bd19509e336484cc7c205e6c26bdba4cf5656a6513ee64d97e8de0350eb484b8e905c9b4b0058b9a14086293fed788599b593a3c16ff  /tmp/maven.tar.gz" | sha512sum -c - \
 && mkdir /opt/maven \
 && tar -xzf /tmp/maven.tar.gz -C /opt/maven --strip-components=1

FROM eclipse-temurin:25.0.5.1_2-jdk-noble
LABEL localmason.image=build
COPY --from=maven /opt/maven /opt/maven
ENV PATH=/opt/maven/bin:$PATH
RUN mvn --version
