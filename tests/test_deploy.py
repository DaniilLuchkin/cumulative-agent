import importlib.util
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("render_nginx", ROOT / "deploy/render_nginx.py")
renderer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(renderer)
deploy_spec = importlib.util.spec_from_file_location('redeploy_local', ROOT / 'deploy/redeploy-local.py')
redeployer = importlib.util.module_from_spec(deploy_spec)
deploy_spec.loader.exec_module(redeployer)


class DeploymentTests(unittest.TestCase):
    def test_ip_validation_prevents_config_injection_and_private_address_certificates(self):
        for address in ("127.0.0.1", "10.0.0.1", "192.168.1.2", "169.254.169.254", "203.0.113.1", "example.com", "1.1.1.1; include secret;", "::1"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                renderer.render(address)

    def test_challenge_bootstrap_exposes_no_plaintext_application(self):
        config = renderer.render("129.146.1.1")
        self.assertIn("location ^~ /.well-known/acme-challenge/", config)
        self.assertIn("return 503;", config)
        self.assertNotIn("proxy_pass", config)
        self.assertNotIn("ssl_certificate", config)

    def test_tls_preserves_acme_challenge_and_owner_auth_headers(self):
        config = renderer.render("129.146.1.1", tls=True)
        self.assertIn("return 308 https://129.146.1.1$request_uri;", config)
        self.assertIn("listen 443 ssl;", config)
        self.assertIn("proxy_pass http://127.0.0.1:8000;", config)
        self.assertIn("proxy_set_header Authorization $http_authorization;", config)
        self.assertIn("location ^~ /.well-known/acme-challenge/", config)
        self.assertNotIn("X-Frame-Options", config)

    def test_install_scripts_parse_as_bash(self):
        subprocess.run(["bash", "-n", str(ROOT / "deploy/install-ubuntu.sh"), str(ROOT / "deploy/enable-ip-https.sh")], check=True)


class LocalRedeployTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.root=Path(self.temp.name)
        self.source=self.root/'source';self.target=self.root/'installed'
        self.package=self.source/'src/cumulative_agent'
        self.installed=self.target/'src/cumulative_agent'
        self.package.mkdir(parents=True);self.installed.mkdir(parents=True)
        for name in ('__init__.py','api.py','service.py','worker.py','web/index.html'):
            file=self.package/name;file.parent.mkdir(parents=True,exist_ok=True)
            file.write_text('version = "new"\n' if file.suffix=='.py' else 'new interface')
            old=self.installed/name;old.parent.mkdir(parents=True,exist_ok=True)
            old.write_text('version = "old"\n' if file.suffix=='.py' else 'old interface')
        self.calls=[]

    def tearDown(self):
        self.temp.cleanup()

    def run_command(self,argv,**kwargs):
        self.calls.append(argv)

    def deploy(self,health=lambda:None):
        return redeployer.redeploy(self.source,self.target,self.root/'backups',run=self.run_command,check_health=health)

    def test_current_working_files_are_installed_with_backup_and_restart(self):
        backup=self.deploy()
        self.assertEqual((self.installed/'api.py').read_text(),'version = "new"\n')
        self.assertEqual((backup/'cumulative_agent/api.py').read_text(),'version = "old"\n')
        self.assertEqual(self.calls[0],['systemctl','stop','cumulative-agent.service'])
        self.assertEqual(self.calls[-1],['systemctl','start','cumulative-agent.service'])
        self.assertTrue((backup/'deployment.json').exists())

    def test_unhealthy_update_restores_previous_runtime_and_starts_service(self):
        def unhealthy():raise RuntimeError('Health check failed')
        with self.assertRaisesRegex(RuntimeError,'Health check failed'):self.deploy(unhealthy)
        self.assertEqual((self.installed/'api.py').read_text(),'version = "old"\n')
        self.assertEqual(self.calls[-1],['systemctl','start','cumulative-agent.service'])

    def test_invalid_python_is_rejected_before_stopping_service(self):
        (self.package/'api.py').write_text('broken(')
        with self.assertRaises(SyntaxError):self.deploy()
        self.assertEqual(self.calls,[])
        self.assertEqual((self.installed/'api.py').read_text(),'version = "old"\n')

    def test_caches_and_dotfiles_are_not_published(self):
        (self.package/'.env').write_text('synthetic-secret')
        cache=self.package/'__pycache__';cache.mkdir();(cache/'api.pyc').write_bytes(b'cache')
        self.deploy()
        self.assertFalse((self.installed/'.env').exists())
        self.assertFalse((self.installed/'__pycache__').exists())
