"""
Test finding and copying single- and multistage firmware updates.
"""

from pathlib import Path
import shutil
import pytest
import endaq.device
from .fake_recorders import RECORDER_PATHS


@pytest.fixture
def dev(tmp_path):
    """ An updateable device, in a temporary directory, that doesn't actually
        get sent the update command.
    """
    for path in RECORDER_PATHS:
        original = endaq.device.getRecorder(path, strict=False)
        if original.canCopyFirmware and (original.mcuType or '').startswith('STM32'):
            root = tmp_path / 'device'
            shutil.copytree(path, root)
            device = type(original)(str(root), strict=False)
            device.command.sent = []
            device.command._updateAll = lambda **kw: device.command.sent.append(kw) or True
            return device
    pytest.fail('No suitable fake recorder')


@pytest.fixture
def makeUpdate(tmp_path):
    """ Function to create source files (names only; contents are fake). """
    def _make(name='update', stages=(0,)):
        src = tmp_path / 'source'
        src.mkdir(exist_ok=True)
        for n in stages:
            f = src / f'{name}{n or ""}.pkg'
            f.write_text(f'{name} {n}')
            Path(f'{f}.sig').write_text(f'sig {n}')
        return src / f'{name}.pkg'
    return _make


def onDevice(dev: endaq.device.Recorder):
    return {p.name for p in (Path(dev.path) / 'SYSTEM').glob('update*')}


def expected(count: int):
    names = [f'update{n or ""}.pkg' for n in range(count)]
    names += [f'{n}.sig' for n in names]
    return set(names)


@pytest.mark.parametrize('pathType', (str, Path))
@pytest.mark.parametrize('name', ('update', 'secure_update'))
@pytest.mark.parametrize('count', (1, 2, 10))
def test_copy(dev, makeUpdate, name, count, pathType):
    """ Test that we copy the correct files given different update inputs """
    fw = makeUpdate(name, range(count))
    assert dev.command.updateDevice(firmware=pathType(fw))
    assert onDevice(dev) == expected(count)
    assert dev.command.sent[0]['secure'] is True

    # Verify the correct source went to each destination
    for n in range(count):
        dest = Path(dev.path, 'SYSTEM', f'update{n or ""}.pkg')
        assert dest.read_bytes() == (fw.parent / f'{name}{n or ""}.pkg').read_bytes()
        assert Path(f'{dest}.sig').read_text() == f'sig {n}'


def test_stale_stages_removed(dev, makeUpdate):
    """ Test that a 2nd update removes files from the first update """
    dev.command.updateDevice(firmware=makeUpdate('old', range(4)))
    dev.command.updateDevice(firmware=makeUpdate('new', range(1)))
    assert onDevice(dev) == expected(1)


def test_other_files_ignored(dev, makeUpdate):
    """ Test that only the correct files are used for the update """
    fw = makeUpdate('update', range(2))
    makeUpdate('secure_update', range(4))
    (fw.parent / 'update10.pkg').write_bytes(b'')
    dev.command.updateDevice(firmware=fw)
    assert onDevice(dev) == expected(2)


def test_bad_source_leaves_device_unchanged(dev, makeUpdate):
    """ Test that the correct errors are raised for missing files """
    dev.command.updateDevice(firmware=makeUpdate('old', range(2)))
    dev.command.sent.clear()

    with pytest.raises(FileNotFoundError, match='gap1.pkg'):
        dev.command.updateDevice(firmware=makeUpdate('gap', (0, 2)))

    unsigned = makeUpdate('unsigned', range(3))
    Path(f'{unsigned.parent / "unsigned2.pkg"}.sig').unlink()
    with pytest.raises(FileNotFoundError, match='unsigned2.pkg.sig'):
        dev.command.updateDevice(firmware=unsigned)

    late = makeUpdate('late', range(3)).parent / 'late1.pkg'
    with pytest.raises(ValueError, match='first file'):
        dev.command.updateDevice(firmware=late)

    assert onDevice(dev) == expected(2)
    assert not dev.command.sent


def test_failed_copy_leaves_no_first_stage(dev, makeUpdate, monkeypatch):
    """ e.g., the device's disk is full. """
    original = shutil.copyfile

    def copyfile(src, dst):
        if str(src).endswith('update1.pkg'):
            raise OSError(28, 'No space left on device')
        return original(src, dst)

    monkeypatch.setattr(shutil, 'copyfile', copyfile)
    with pytest.raises(OSError):
        dev.command.updateDevice(firmware=makeUpdate('update', range(3)))
    assert 'update.pkg' not in onDevice(dev)
    assert not dev.command.sent


def test_manually_copied(dev, makeUpdate):
    """ With no filenames given, files already on the device are used. """
    fw = makeUpdate('update', range(3))
    for f in fw.parent.iterdir():
        shutil.copy(f, Path(dev.path, 'SYSTEM'))
    assert dev.command.updateDevice()
    assert onDevice(dev) == expected(3)

    with pytest.raises(FileNotFoundError):
        dev.command.updateDevice(clean=True)
    assert not onDevice(dev)
