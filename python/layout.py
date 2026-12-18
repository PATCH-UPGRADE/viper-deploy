import asyncio
import os
from pathlib import Path
from urllib.parse import quote

from dotenv import load_dotenv

from carthage import *
from carthage import oci, podman
from carthage.modeling import *
from carthage.network import V4Config
from carthage_aws import *


POSTGRES_IMAGE = 'docker.io/library/postgres:17-alpine'
INNGEST_IMAGE = 'docker.io/inngest/inngest:v1.17.2'
VIPER_IMAGE = 'ghcr.io/patch-upgrade/viper:latest'
ROOT = Path(__file__).resolve().parents[1]
POSTGRES_VOLUME = 'viper-postgres-data'
POSTGRES_ENV = ('POSTGRES_DB', 'POSTGRES_USER', 'POSTGRES_PASSWORD')
INNGEST_ENV = ('INNGEST_EVENT_KEY', 'INNGEST_SIGNING_KEY')
VIPER_ENV = (
    'BETTER_AUTH_SECRET', 'CREDENTIAL_ENCRYPTION_KEY', 'BETTER_AUTH_URL',
    'NEXT_PUBLIC_APP_URL', 'VIPER_DEPLOYMENT', 'VIPER_FEATURES',
)
VIPER_OPTIONAL_ENV = (
    'SMTP_HOST', 'SMTP_PORT', 'SMTP_SECURE', 'SMTP_USER', 'SMTP_PASS', 'SMTP_FROM',
    'RESEND_API_KEY', 'RESEND_WEBHOOK_SECRET', 'RESEND_FROM_EMAIL', 'HOSPITAL_IDENTIFIER',
    'DOMAIN_WHITELIST', 'GOOGLE_OAUTH_CLIENT_ID', 'GOOGLE_OAUTH_CLIENT_SECRET',
    'GITHUB_OAUTH_CLIENT_ID', 'GITHUB_OAUTH_CLIENT_SECRET',
    'MICROSOFT_OAUTH_CLIENT_ID', 'MICROSOFT_OAUTH_CLIENT_SECRET', 'MICROSOFT_OAUTH_TENANT_ID',
    'OPENAI_API_KEY', 'NETWORK_FLOW_URL', 'NETWORK_FLOW_TOKEN',
)


def prepare_environment():
    missing = [key for key in POSTGRES_ENV + INNGEST_ENV + VIPER_ENV if not os.getenv(key)]
    if missing:
        raise ValueError(f'Set {", ".join(missing)} in {ROOT / ".env"} or your shell')

    db, user, password = (quote(os.environ[key], safe='') for key in POSTGRES_ENV)
    os.environ['DATABASE_URL'] = f'postgresql://{user}:{password}@postgres:5432/{db}'


class ViperDatabase(SetupTaskMixin):
    def __init__(self, postgres, **kwargs):
        super().__init__(**kwargs)
        self.postgres = postgres
        self.podman = postgres.podman

    async def async_ready(self):
        # Resolve the tag once so migration and seed use the same image.
        self.image = str(await self.podman('pull', '--quiet', VIPER_IMAGE, _log=False)).strip()
        await self.run('./node_modules/.bin/prisma', 'migrate', 'deploy')
        # Keep the seed record outside Prisma's public schema.
        await self.sql("""
            CREATE SCHEMA IF NOT EXISTS viper_deploy;
            CREATE TABLE IF NOT EXISTS viper_deploy.seeds (
                name text PRIMARY KEY, completed_at timestamptz DEFAULT now()
            );
        """)
        await super().async_ready()  # Run the initial seed task if needed.

    async def sql(self, statement):
        result = await self.postgres.container_exec(
            'psql', '-XAt', '-v', 'ON_ERROR_STOP=1', '-U', os.environ['POSTGRES_USER'],
            '-d', os.environ['POSTGRES_DB'], '-c', statement)
        return str(result).strip()

    async def run(self, *command, **kwargs):
        await self.podman(
            'run', '--rm', '--network=viper-network', '--env=DATABASE_URL',
            self.image, *command, _log=False, **kwargs)

    @setup_task('Seed Viper data')
    async def seed(self):
        await self.run('npm', 'run', 'db:seed', _out=os.devnull)
        await self.sql("INSERT INTO viper_deploy.seeds (name) VALUES ('initial')")

    @seed.check_completed()
    async def seed(self):
        return await self.sql("SELECT 1 FROM viper_deploy.seeds WHERE name = 'initial'") == '1'


class ServiceContainer(podman.PodmanContainer):
    # Carthage deploys machines concurrently. Share the same deployment with
    # dependents, including any failure, so migrations only run once.
    _deployment = None

    async def deploy(self):
        if self._deployment is None:
            self._deployment = asyncio.create_task(self.deploy_service())
        return await self._deployment

    async def deploy_service(self):
        await super().deploy()

    async def deploy_dependency(self, name):
        model = await self.ainjector.get_instance_async(InjectionKey(name, _ready=False))
        return await model.machine.deploy()


class PostgresContainer(ServiceContainer):
    async def deploy_service(self):
        prepare_environment()
        await super().deploy_service()
        await self.wait_for_postgres()
        database = await self.ainjector(ViperDatabase, postgres=self)
        return database.image

    async def wait_for_postgres(self):
        try:
            async with asyncio.timeout(90):
                while True:
                    result = await self.podman(
                        'inspect', '--format={{.State.Health.Status}}', self.full_name,
                        _log=False)
                    status = str(result).strip()
                    if status == 'healthy':
                        return
                    if status != 'starting':
                        raise RuntimeError(f'{self.full_name} health check: {status}')
                    await asyncio.sleep(2)
        except TimeoutError:
            raise TimeoutError(f'{self.full_name} was not healthy within 90 seconds') from None


class ViperContainer(ServiceContainer):
    async def deploy_service(self):
        self.oci_container_image = await self.deploy_dependency('postgres')
        await super().deploy_service()
        await self.wait_for_http('http://127.0.0.1:3000/login')
        return self

    async def wait_for_http(self, url):
        # Probe from the app network without publishing another port or requiring curl.
        probe = """fetch(process.argv[1], {signal: AbortSignal.timeout(2000)})
            .then(r => console.log(r.status)).catch(() => console.log('unreachable'))"""
        async with asyncio.timeout(60):
            while True:
                result = await self.container_exec('node', '-e', probe, url)
                if str(result).strip() == '200':
                    return
                await asyncio.sleep(2)


class InngestContainer(ServiceContainer):
    async def deploy_service(self):
        viper = await self.deploy_dependency('viper')
        await super().deploy_service()
        await viper.wait_for_http('http://inngest:8288/health')


@inject(ainjector=AsyncInjector)
async def build_layout(ainjector):
    load_dotenv(ROOT / '.env', interpolate=False)

    class layout(CarthageLayout):
        layout_name = 'viper'
        domain = 'viper-xi.app'

        class viper_net(NetworkModel):
            v4_config = V4Config(network="10.15.165.0/26")

        @provides(podman.podman_container_host)
        class hypervisor(MachineModel):
            name = 'hypervisor'
            add_provider(machine_implementation_key, dependency_quote(AwsSsmVm))
            disk_sizes = (40,)
            aws_instance_type = 't3.large'
            cloud_init = False
            aws_iam_profile = 'IACDeploySSM'
            add_provider(InjectionKey("aws_ami"),
                image_provider(owner='099720109477',
                               name='ubuntu/images/hvm-ssd-gp3/ubuntu-noble-24.04-amd64-server-*'))

            class net_config(NetworkConfigModel):
                add('eth0', mac=None, net=InjectionKey('viper_net'),
                    v4_config=V4Config(dhcp=True, public_address=False))

            class install_packages(MachineCustomization):
                @setup_task('Install packages')
                async def install_podman(self):
                    await self.run_command('apt-get', 'update')
                    await self.run_command(
                        'apt-get', '-y', 'install', 'socat', 'openssl',
                        'openssh-sftp-server', 'podman', 'containers-storage',
                        'netavark', 'aardvark-dns')

        class viper_network(NetworkModel):
            name = 'viper-network'

        @provides(InjectionKey(podman.PodmanVolume, name=POSTGRES_VOLUME))
        class postgres_data(podman.PodmanVolume):
            name = POSTGRES_VOLUME

        @provides(InjectionKey(podman.PodmanVolume, name='viper-inngest-data'))
        class inngest_data(podman.PodmanVolume):
            name = 'viper-inngest-data'

        @provides(InjectionKey(podman.PodmanVolume, name='viper-data'))
        class viper_data(podman.PodmanVolume):
            name = 'viper-data'

        class postgres(MachineModel):
            name = 'postgres'
            add_provider(machine_implementation_key, dependency_quote(PostgresContainer))
            add_provider(oci.oci_container_image, POSTGRES_IMAGE)
            add_provider(oci.OciMount(
                source=InjectionKey('postgres_data'),
                destination='/var/lib/postgresql/data'))
            for key in POSTGRES_ENV:
                add_provider(oci.OciEnviron(key))
            podman_options = (
                '--network-alias=postgres',
                '--health-cmd=pg_isready -q -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"',
                '--health-interval=10s',
                '--health-timeout=5s',
                '--health-retries=5',
            )

            class net_config(NetworkConfigModel):
                add('eth0', mac=None, net=InjectionKey('viper_network'))

        class viper(MachineModel):
            name = 'viper'
            add_provider(machine_implementation_key, dependency_quote(ViperContainer))
            add_provider(oci.oci_container_image, VIPER_IMAGE)
            add_provider(oci.OciMount(source=InjectionKey('viper_data'), destination='/srv/stamps'))
            add_provider(oci.OciExposedPort(3000, host_ip='127.0.0.1', host_port=3000))
            for key in VIPER_ENV + INNGEST_ENV + ('DATABASE_URL',):
                add_provider(oci.OciEnviron(key))
            for key in VIPER_OPTIONAL_ENV:
                if os.getenv(key):
                    add_provider(oci.OciEnviron(key))
            add_provider(oci.OciEnviron('INNGEST_BASE_URL=http://inngest:8288'))
            add_provider(oci.OciEnviron('INNGEST_SERVE_HOST=http://viper:3000'))
            podman_options = ('--network-alias=viper',)
            # Bypass the image's development migration and seed command.
            oci_command = ('npm', 'start')

            class net_config(NetworkConfigModel):
                add('eth0', mac=None, net=InjectionKey('viper_network'))

        class inngest(MachineModel):
            name = 'inngest'
            add_provider(machine_implementation_key, dependency_quote(InngestContainer))
            add_provider(oci.oci_container_image, INNGEST_IMAGE)
            add_provider(oci.OciMount(source=InjectionKey('inngest_data'), destination='/data'))
            for key in INNGEST_ENV:
                add_provider(oci.OciEnviron(key))
            podman_options = ('--network-alias=inngest',)
            oci_command = ('inngest', 'start', '--sqlite-dir=/data',
                           '--sdk-url=http://viper:3000/api/inngest', '--poll-interval=60')

            class net_config(NetworkConfigModel):
                add('eth0', mac=None, net=InjectionKey('viper_network'))

    return await ainjector(layout)
