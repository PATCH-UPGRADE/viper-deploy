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
VIPER_IMAGE = 'ghcr.io/patch-upgrade/viper:latest'
ROOT = Path(__file__).resolve().parents[1]
POSTGRES_VOLUME = 'viper-postgres-data'
POSTGRES_ENV = ('POSTGRES_DB', 'POSTGRES_USER', 'POSTGRES_PASSWORD')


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
        db, user, password = (quote(os.environ[key], safe='') for key in POSTGRES_ENV)
        url = f'postgresql://{user}:{password}@postgres:5432/{db}'
        await self.podman(
            'run', '--rm', '--network=viper-network', '--env=DATABASE_URL',
            self.image, *command, _env={**os.environ, 'DATABASE_URL': url},
            _log=False, **kwargs)

    @setup_task('Seed Viper data')
    async def seed(self):
        await self.run('npm', 'run', 'db:seed', _out=os.devnull)
        await self.sql("INSERT INTO viper_deploy.seeds (name) VALUES ('initial')")

    @seed.check_completed()
    async def seed(self):
        return await self.sql("SELECT 1 FROM viper_deploy.seeds WHERE name = 'initial'") == '1'


class PostgresContainer(podman.PodmanContainer):
    async def deploy(self):
        missing = [key for key in POSTGRES_ENV if not os.environ.get(key)]
        if missing:
            raise ValueError(f'Set {", ".join(missing)} in {ROOT / ".env"} or your shell')
        await super().deploy()
        await self.wait_for_postgres()
        await self.ainjector(ViperDatabase, postgres=self)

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


@inject(ainjector=AsyncInjector)
async def build_layout(ainjector):
    load_dotenv(ROOT / '.env', interpolate=False) # Intended for locally-driven deployments; may be removed later once this moves towards CI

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

    return await ainjector(layout)
