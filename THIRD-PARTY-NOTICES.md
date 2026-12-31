# Third-party notices and source code

Aurea includes third-party components governed by their own licenses. The Aurea
license does not restrict rights granted by those licenses, including the
applicable rights to modify, replace and debug third-party libraries.

## License and copyright notices

The images distributed by Tecna retain the applicable third-party notices:

- Dashboard and Modeler: `THIRD-PARTY-NOTICES.txt` in the respective frontend
  distribution (`/app/` and `/app/modeler/` in their container images).
- Java components: license and notice files in the individual JARs and WARs
  (typically under `META-INF/`), including the Oracle JDBC and security libraries.
  The Engine also includes `/usr/local/tomcat/THIRD-PARTY-NOTICES.txt` for
  manually supplied libraries.
- Java runtime and base image packages: the legal files of the JRE, the operating
  system package copyright/license files and the notices supplied by upstream.
- Tomcat and Keycloak: the license and notice files in their distributions.

The PostgreSQL, RabbitMQ, Nginx, Mailpit, imgproxy and llama.cpp images referenced
directly from upstream registries are supplied by their respective publishers.
The optional local language model uses [llama.cpp](https://github.com/ggml-org/llama.cpp)
and downloads [Qwen3-4B-Instruct-2507 in GGUF format](https://huggingface.co/unsloth/Qwen3-4B-Instruct-2507-GGUF)
separately on first start.

## Corresponding source code

For each public Aurea release, corresponding source materials required by the
applicable third-party licenses are made available without additional charge
alongside that release on [GitHub Releases](https://github.com/aurea-platform/aurea-bootstrap/releases),
either as source archives or as verified links to the corresponding versions
where the license permits this. This covers the relevant third-party components
of Tecna's container images, including applicable runtime and operating system
packages, their patches and build materials.

For questions about third-party notices or source materials, use the
[Aurea contact page](https://aurea.software/contact/) and specify the Aurea release,
image and component concerned.
