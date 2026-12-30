from ansys.visor.viewer.vtk.export.simulation_time_format import format_simulation_time


def test_format_simulation_time_plain():
    assert format_simulation_time(1.5) == "1.5"


def test_format_simulation_time_scientific():
    assert format_simulation_time(1e-5) == "1.0000e-05"