"""Run from code/ctf-sync: python3 -m unittest discover -s tests"""
import unittest

from ctf_sync.compose import MAX_SERVICES, ComposeError, parse_compose

WEB_DB = """
services:
  web:
    build: ./web
    ports: ["8080:80"]
    environment:
      DB_HOST: db
      DEBUG: false
    depends_on: [db]
  db:
    image: postgres:16
    environment:
      - POSTGRES_PASSWORD=secret
    command: postgres -c log_statement=all
"""


class ParseCompose(unittest.TestCase):
    def test_web_and_db(self):
        services, warnings = parse_compose(WEB_DB)
        web, db = services
        self.assertEqual((web.name, web.context, web.dockerfile, web.port), ("web", "web", "Dockerfile", 80))
        self.assertEqual(web.env, {"DB_HOST": "db", "DEBUG": "false"})
        self.assertEqual((db.image, db.context, db.port), ("postgres:16", "", 0))
        self.assertEqual(db.env, {"POSTGRES_PASSWORD": "secret"})
        self.assertEqual(db.args, ["postgres", "-c", "log_statement=all"])
        self.assertIsNone(db.command)
        self.assertEqual(warnings, ["service 'web': 'depends_on' is ignored"])

    def test_exposed_service_comes_first(self):
        services, _ = parse_compose("services:\n  db: {image: redis}\n  app: {image: a, ports: ['5000']}\n")
        self.assertEqual([s.name for s in services], ["app", "db"])
        self.assertEqual(services[0].to_scenario(), {"name": "app", "image": "a", "port": 5000})

    def test_build_context_relative_to_compose_file(self):
        doc = "services:\n  app:\n    build: {context: ../app, dockerfile: Dockerfile.prod}\n    ports: ['80']\n"
        (app,), _ = parse_compose(doc, "deploy/docker-compose.yml")
        self.assertEqual((app.context, app.dockerfile), ("app", "Dockerfile.prod"))

    def test_entrypoint_maps_to_command(self):
        (s,), _ = parse_compose("services:\n  a: {image: x, entrypoint: [sh, -c], command: 'echo hi', ports: [80]}\n")
        self.assertEqual((s.command, s.args), (["sh", "-c"], ["echo", "hi"]))

    def test_port_formats(self):
        for entry, want in [("'80'", 80), ("'127.0.0.1:8080:80/tcp'", 80), ("{target: 22, published: 2222}", 22)]:
            (s,), _ = parse_compose(f"services:\n  a:\n    image: x\n    ports: [{entry}]\n")
            self.assertEqual(s.port, want, entry)

    def test_unquoted_port_mappings_are_not_base60(self):
        # YAML 1.1 reads 22:22 as 1342 and 2222:22 as 133342; compose reads them as strings.
        for entry, want in [("22:22", 22), ("2222:22", 22), ("21:21", 21), ("8080", 8080), ("80", 80)]:
            (s,), _ = parse_compose(f"services:\n  a:\n    image: x\n    ports:\n      - {entry}\n")
            self.assertEqual(s.port, want, entry)

    def test_yaml12_booleans(self):
        (s,), _ = parse_compose("services:\n  a:\n    image: x\n    ports: [80]\n"
                                "    environment: {MODE: on, OK: yes, DEBUG: true}\n")
        self.assertEqual(s.env, {"MODE": "on", "OK": "yes", "DEBUG": "true"})

    def test_reuses_image_built_by_other_service(self):
        doc = ("services:\n  web: {build: ., image: myapp, ports: ['80']}\n"
               "  worker: {image: myapp, command: [python, worker.py]}\n  db: {image: redis}\n")
        web, worker, db = parse_compose(doc)[0]
        self.assertEqual((worker.image, worker.image_of), ("", "web"))
        self.assertEqual((db.image, db.image_of), ("redis", ""))

    def test_restart_keep_running_allowed(self):
        for value in ("always", "unless-stopped"):
            (s,), warnings = parse_compose(f"services:\n  a: {{image: x, ports: [80], restart: {value}}}\n")
            self.assertEqual(warnings, [])

    def test_lenient_values(self):
        doc = ("services:\n  data:\n    build: {context: ..web, dockerfile: }\n"
               "    command: [app, --debug, true]\n    ports: ['8080:80', '8081:80']\n")
        (s,), warnings = parse_compose(doc)
        self.assertEqual((s.context, s.dockerfile, s.args), ("..web", "Dockerfile", ["app", "--debug", "true"]))
        self.assertEqual(warnings, [])

    def test_numeric_expose(self):
        services, _ = parse_compose("services:\n  app1: {image: x, ports: [80]}\n  db: {image: y}\n", expose="app1")
        self.assertEqual(services[0].name, "app1")

    def test_image_reuse_normalizes_refs(self):
        refs = {"chall-app:latest": "web", "docker.io/library/chall-app": "web",
                "library/chall-app": "web", "chall-app:2": ""}
        for ref, want in refs.items():
            doc = f"services:\n  web: {{build: ., image: chall-app, ports: ['80']}}\n  w: {{image: '{ref}'}}\n"
            _, w = parse_compose(doc)[0]
            self.assertEqual(w.image_of, want, ref)

    def test_numeric_service_name_rejected(self):
        # Resolvers read an all-digit name as an IP address, so hostAliases can't make it resolve.
        self.assertRejected("services:\n  123: {image: x, ports: ['80']}\n", "service name '123'")
        self.assertRejected('services:\n  "web\\n": {image: x, ports: ["80"]}\n', "service name")

    def test_extension_fields_ignored(self):
        doc = ("x-base: &base\n  image: x\n  environment: {A: '1'}\n"
               "services:\n  a:\n    <<: *base\n    x-note: hi\n    ports: ['80']\n")
        (s,), warnings = parse_compose(doc)
        self.assertEqual((s.image, s.env, warnings), ("x", {"A": "1"}, []))

    def test_dockerfile_inside_context(self):
        doc = "services:\n  a:\n    build: {context: web, dockerfile: docker/Dockerfile.prod}\n    ports: ['80']\n"
        (s,), _ = parse_compose(doc)
        self.assertEqual((s.context, s.dockerfile), ("web", "docker/Dockerfile.prod"))

    def test_explicit_expose(self):
        doc = "services:\n  a: {image: x, ports: ['80']}\n  b: {image: y, ports: ['81']}\n"
        services, _ = parse_compose(doc, expose="b")
        self.assertEqual([(s.name, s.port) for s in services], [("b", 81), ("a", 0)])

    def test_expose_via_expose_key(self):
        services, _ = parse_compose("services:\n  a: {image: x, expose: ['9000']}\n", expose="a")
        self.assertEqual(services[0].port, 9000)

    def test_dollar_escapes_and_shell_substitution_allowed(self):
        doc = ("services:\n  a:\n    image: x\n    ports: [80]\n    command: [sh, -c, 'echo $$HOME $(date) costs 5$']\n"
               "    environment: {P: 'pa$$word'}\n    entrypoint: null\n")
        (s,), _ = parse_compose(doc)
        self.assertEqual((s.args[2], s.env["P"], s.command), ("echo $$HOME $(date) costs 5$", "pa$$word", None))

    def test_env_values(self):
        doc = ("services:\n  a:\n    image: x\n    ports: [80]\n"
               "    environment: {T: 2024-01-01t10:00:00Z, D: 2024-01-01, P: 'a$$(b)', SEP: =}\n")
        (s,), _ = parse_compose(doc)
        self.assertEqual(s.env, {"T": "2024-01-01t10:00:00Z", "D": "2024-01-01", "P": "a$$(b)", "SEP": "="})
        self.assertRejected("services:\n  a: {image: x, ports: [80], environment: {U: 'x://$(PASS)@db'}}\n", "expanded by Kubernetes")
        self.assertRejected("services:\n  a: {image: x, ports: [80], environment: {O: [a, b]}}\n", "single value")
        self.assertRejected("services:\n  a: {image: x, ports: [80], environment: ['=v']}\n", "name '' is invalid")

    def test_unbalanced_quote_names_the_field(self):
        self.assertRejected("services:\n  a: {image: x, ports: [80], command: \"echo 'hi\"}\n",
                            "service 'a': command: No closing quotation")

    def test_unpublished_ports_warned(self):
        doc = "services:\n  web: {image: x, ports: ['80']}\n  admin: {image: y, ports: ['8081']}\n"
        _, warnings = parse_compose(doc, expose="web")
        self.assertEqual(warnings, ["service 'admin': ports are not published, only 'web' is reachable"])

    def test_interpolation_rejected_everywhere(self):
        for doc in ["services:\n  a: {image: x, ports: [80], environment: {U: 'postgres://$DB_PASS@db'}}\n",
                    "services:\n  a: {image: 'postgres:${PG_TAG:-16}', ports: [80]}\n",
                    "services:\n  a: {build: '$CTX', ports: [80]}\n",
                    "services:\n  a: {image: x, ports: [80], command: 'echo $_X'}\n",
                    "services:\n  a: {image: x, ports: [80], command: 'echo $$$X'}\n"]:
            self.assertRejected(doc, "interpolation")

    def assertRejected(self, doc, fragment, **kw):
        with self.assertRaises(ComposeError) as cm:
            parse_compose(doc, **kw)
        self.assertIn(fragment, str(cm.exception))

    def test_rejections(self):
        self.assertRejected("services:\n  a: {image: x, ports: [80], volumes: ['./d:/d']}\n", "'volumes' is not supported")
        self.assertRejected("services:\n  a: {image: x, ports: [80], privileged: true}\n", "'privileged' is not supported")
        self.assertRejected("services:\n  a: {image: x, ports: [80]}\nvolumes: {data: {}}\n", "top-level volumes")
        self.assertRejected("services:\n  my_app: {image: x, ports: [80]}\n", "service name 'my_app'")
        self.assertRejected("services:\n  a: {ports: [80]}\n", "needs build or image")
        self.assertRejected("services:\n  a: {image: x, ports: [80]}\n  b: {image: y, expose: [80]}\n", "both use port 80")
        self.assertRejected("services:\n  a: {image: x, ports: [80]}\n  b: {image: y, ports: [81]}\n", "ambiguous")
        self.assertRejected("services:\n  a: {image: x}\n", "ambiguous")
        self.assertRejected("services:\n  a: {image: x}\n", "declares no port", expose="a")
        self.assertRejected("services:\n  a: {image: x, ports: [80]}\n", "no service named 'b'", expose="b")
        self.assertRejected("services:\n  a: {image: x, ports: ['8000-8010']}\n", "ranges are not supported")
        self.assertRejected("services:\n  a: {build: ../../etc, ports: [80]}\n", "inside the challenge directory")
        self.assertRejected("services:\n  a: {image: x, ports: [80], environment: [TOKEN]}\n", "KEY=value")
        self.assertRejected("services:\n  a: {image: x, ports: [80], environment: {TOKEN: }}\n", "has no value")
        many = "services:\n" + "".join(f"  s{i}: {{image: x, expose: ['{1000 + i}']}}\n" for i in range(MAX_SERVICES + 1))
        self.assertRejected(many, "at most")
        self.assertRejected("services: {}\n", "no services")
        self.assertRejected("services:\n  a: {image: x, ports: '80'}\n", "ports must be a list")
        self.assertRejected("services:\n  a: {image: x, expose: 80}\n", "expose must be a list", expose="a")
        self.assertRejected("services:\n  a: {image: x, ports: [{published: 80}]}\n", "cannot read port")
        self.assertRejected("services:\n  a: {build: {context: web, dockerfile: ../Dockerfile}, ports: [80]}\n",
                            "inside the build context")
        self.assertRejected("services:\n  a: {image: x, ports: ['53:53/udp']}\n", "only TCP")
        self.assertRejected("services:\n  a: {image: x, ports: [{target: 53, protocol: udp}]}\n", "only TCP")
        self.assertRejected("services:\n  a: {image: x, ports: [80], entrypoint: []}\n", "empty value")
        self.assertRejected("services:\n  a: {image: x, ports: [80], command: ''}\n", "empty value")
        self.assertRejected("services:\n  a: {image: x, ports: [80]}\n  seed: {image: y, restart: no}\n", "must keep running")
        self.assertRejected("services:\n  a: {image: x, ports: [80], restart: on-failure}\n", "must keep running")
        self.assertRejected("services:\n  a: {image: x, ports: [80], environment: {U: '${USER:-x}'}}\n", "interpolation")
        self.assertRejected("services:\n  a: {image: x, ports: [80], command: 'echo ${HOME}'}\n", "interpolation")
        self.assertRejected("services:\n  1: {image: x, ports: [80]}\n  '1': {image: y}\n", "same name")
        self.assertRejected("services:\n  a: {image: x, ports: ['8080:${APP_PORT}']}\n", "interpolation")
        self.assertRejected("x: [\n", "invalid YAML")


if __name__ == "__main__":
    unittest.main()
